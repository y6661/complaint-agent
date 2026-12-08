"""后台会话、访问范围和凭据校验。"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time

from fastapi import HTTPException, Request

from . import config, db, rbac

COOKIE = "complaint_staff"
STAFF_TTL = 3600
_LOCK = threading.Lock()
_ATTEMPTS: dict[str, tuple[float, int]] = {}

with db._lock:
    db._db.executescript("""
        CREATE TABLE IF NOT EXISTS staff_sessions (
            token_hash TEXT PRIMARY KEY, name TEXT NOT NULL,
            credential_tag TEXT NOT NULL, expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_staff_session_expiry ON staff_sessions(expires_at);
        CREATE TABLE IF NOT EXISTS staff_assignments (
            kind TEXT NOT NULL, object_id INTEGER NOT NULL, name TEXT NOT NULL,
            PRIMARY KEY(kind, object_id)
        );
    """)


db.add_columns("staff_sessions", {"oidc_identity": "TEXT NOT NULL DEFAULT ''"})


def staff_table() -> dict[str, dict]:
    staff = {}
    if config.ADMIN_TOKEN:
        staff["admin"] = {"name": "admin", "role": "admin", "token": config.ADMIN_TOKEN}
    for item in filter(None, (x.strip() for x in config.STAFF_TOKENS.split(","))):
        name, role, token = (item.split(":", 2) + ["", ""])[:3]
        if not name or name in staff or role not in rbac.ROLES or len(token) < 12:
            raise RuntimeError("STAFF_TOKENS 包含无效账号、重复身份、角色或口令")
        if any(hmac.compare_digest(token.encode(), x["token"].encode()) for x in staff.values()):
            raise RuntimeError("后台账号必须使用独立口令")
        staff[name] = {"name": name, "role": role, "token": token}
    return staff


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _tag(staff: dict, secret: bytes) -> str:
    return hmac.new(secret, (staff["role"] + ":" + staff["token"]).encode(), hashlib.sha256).hexdigest()


def staff_by_password(token: str) -> dict | None:
    if not token:
        return None
    return next((s for s in staff_table().values()
                 if hmac.compare_digest(token.encode(), s["token"].encode())), None)


def login_attempt(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with _LOCK:
        if len(_ATTEMPTS) >= 2048:
            for addr, (expires, _) in list(_ATTEMPTS.items()):
                if expires <= now:
                    del _ATTEMPTS[addr]
        expires, count = _ATTEMPTS.get(peer, (0, 0))
        if expires <= now:
            expires, count = now + 60, 0
        if count >= 10 or (len(_ATTEMPTS) >= 2048 and peer not in _ATTEMPTS):
            raise HTTPException(429, "尝试次数过多，请稍后再试", headers={"Retry-After": "60"})
        _ATTEMPTS[peer] = (expires, count + 1)
    return peer


def open_session(staff: dict, peer: str, secret: bytes, old_token: str = "", oidc_identity: str = "") -> str:
    now = int(time.time())
    new_token = secrets.token_urlsafe(32)
    with _LOCK:
        _ATTEMPTS.pop(peer, None)
    close_session(old_token)
    db.x("DELETE FROM staff_sessions WHERE expires_at<=?", (now,))
    db.x("INSERT INTO staff_sessions(token_hash,name,credential_tag,expires_at,oidc_identity) VALUES(?,?,?,?,?)",
         (digest(new_token), staff["name"], _tag(staff, secret), now + STAFF_TTL, oidc_identity))
    return new_token


def close_session(token: str):
    if token:
        db.x("DELETE FROM staff_sessions WHERE token_hash=?", (digest(token),))


def session_staff(token: str, secret: bytes) -> dict | None:
    if not token:
        return None
    row = db.one("SELECT name,credential_tag,oidc_identity FROM staff_sessions WHERE token_hash=? AND expires_at>?",
                 (digest(token), int(time.time())))
    staff = staff_table().get(row["name"]) if row else None
    if not staff or not hmac.compare_digest(row["credential_tag"], _tag(staff, secret)):
        return None
    if row["oidc_identity"]:
        from . import staff_sso
        if not staff_sso.session_allowed(row["oidc_identity"], staff["name"]):
            return None
    return staff


def same_origin(request: Request):
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and origin != f"{request.url.scheme}://{request.url.netloc}"
    ):
        raise HTTPException(403, "管理操作要求同源请求")


def check_object(staff: dict, kind: str, object_id: int):
    if staff["role"] == "admin":
        return
    if not db.one("SELECT 1 FROM staff_assignments WHERE kind=? AND object_id=? AND name=?",
                  (kind, object_id, staff["name"])):
        raise HTTPException(404, "未找到可访问的记录")
    if kind == "case":  # V2 No.016：场景范围
        c = db.one("SELECT scenario FROM cases WHERE id=?", (object_id,))
        if c and not scenario_allowed(staff, c["scenario"]):
            raise HTTPException(404, "未找到可访问的记录")
    if not platform_allowed(staff, object_platform(kind, object_id)):  # V2.1：业务平台范围
        raise HTTPException(404, "未找到可访问的记录")


def assigned_filter(staff: dict, kind: str, id_column: str) -> tuple[str, tuple]:
    if staff["role"] == "admin":
        return "1=1", ()
    cond, args = f"{id_column} IN (SELECT object_id FROM staff_assignments WHERE kind=? AND name=?)", (kind, staff["name"])
    sc = (get_scope(staff["name"]) or {}).get("scenarios") if kind == "case" else None
    if sc:  # V2 No.016：场景范围
        cond += f" AND {id_column} IN (SELECT id FROM cases WHERE scenario IN ({','.join('?' * len(sc))}))"
        args = (*args, *sc)
    ps = staff_platforms(staff)
    if ps:  # V2.1：业务平台范围
        marks = ",".join("?" * len(ps))
        sub = {"case": f"SELECT id FROM cases WHERE platform_id IN ({marks})",
               "ticket": f"SELECT t.id FROM tickets t JOIN users u ON u.id=t.user_id WHERE u.platform_id IN ({marks})",
               "session": f"SELECT s.id FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.platform_id IN ({marks})"}[kind]
        cond += f" AND {id_column} IN ({sub})"
        args = (*args, *ps)
    return cond, args


# V2.1：有业务平台范围的员工只能调用已经按平台过滤的后台接口；其他接口（统计、导出、配置、全局检索…）
# 一律拒绝（fail-closed）。新增接口默认不在这里，所以不会因为忘了加过滤而泄露其他平台的数据。
PLATFORM_AWARE_ROUTES = {
    "/admin/api/me", "/admin/api/logout",
    "/admin/api/cases", "/admin/api/cases/{cid}", "/admin/api/cases/{cid}/approve", "/admin/api/cases/{cid}/dismiss",
    "/admin/api/cases/{cid}/ocr", "/admin/api/cases/{cid}/rerun", "/admin/api/cases/{cid}/appeal", "/admin/api/cases/{cid}/decisions",
    "/admin/api/routing/{cid}", "/admin/api/review/queue", "/admin/api/review/cases/{cid}/votes",
    "/admin/api/appeals/{cid}/context",
    "/admin/api/sessions", "/admin/api/sessions/{sid}", "/admin/api/sessions/{sid}/reply", "/admin/api/sessions/{sid}/release",
    "/admin/api/tickets", "/admin/api/tickets/{tid}",
    "/admin/api/plan-ab/reviews", "/admin/api/plan-ab/reviews/{no}", "/admin/api/plan-ab/reviews/{no}/supplements",
}


def platform_gate(staff: dict, route_path: str):
    if staff_platforms(staff) is not None and route_path not in PLATFORM_AWARE_ROUTES:
        raise HTTPException(403, "你的账号限定了业务平台范围，这个接口还不支持按平台隔离，已拒绝")


# ---------------- V2 No.016：临时授权与二次验证 ----------------
with db._lock:
    db._db.executescript("""
        CREATE TABLE IF NOT EXISTS staff_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, perm TEXT NOT NULL,
            granted_by TEXT NOT NULL, reason TEXT DEFAULT '', created_at TEXT, expires_at TEXT NOT NULL, revoked INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_staff_grants ON staff_grants(name, perm);
    """)

MAX_GRANT_HOURS = 72


def grant(name: str, perm: str, granted_by: dict, hours: int, reason: str) -> dict:
    """管理员给某个员工临时加一个权限点（最多 72 小时）。不能给自己授权；不能临时授予生产发布和授权管理本身。"""
    import datetime as dt
    if name == granted_by["name"]:
        raise ValueError("不能给自己临时授权")
    if name not in staff_table():
        raise ValueError("没有这个员工账号")
    if perm not in rbac.PERMS or perm in ("grant.manage", "system.config", "release.production"):
        raise ValueError("这个权限点不能临时授予")
    if not reason.strip():
        raise ValueError("临时授权必须写明原因")
    hours = max(1, min(int(hours), MAX_GRANT_HOURS))
    exp = (dt.datetime.now() + dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    gid = db.x("INSERT INTO staff_grants(name,perm,granted_by,reason,created_at,expires_at) VALUES(?,?,?,?,?,?)",
               (name, perm, granted_by["name"], reason[:300], db.now(), exp))
    return db.one("SELECT * FROM staff_grants WHERE id=?", (gid,))


def revoke_grant(gid: int):
    db.x("UPDATE staff_grants SET revoked=1 WHERE id=?", (gid,))


def has_grant(name: str, perm: str) -> bool:
    return bool(db.one("SELECT 1 FROM staff_grants WHERE name=? AND perm=? AND revoked=0 AND expires_at>?",
                       (name, perm, db.now())))


def grants(active_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM staff_grants" + (" WHERE revoked=0 AND expires_at>?" if active_only else "") + " ORDER BY id DESC LIMIT 200"
    return db.q(sql, (db.now(),) if active_only else ())


def step_up(staff: dict, password: str):
    """二次验证：高危操作（生产发布、回滚、全局急停、临时授权）要求重新输入本人口令。"""
    found = staff_by_password(password or "")
    if not found or found["name"] != staff["name"]:
        raise HTTPException(403, "需要二次验证：请重新输入你本人的后台口令")


# ---------------- V2 No.016：数据范围（场景、环境、操作类型、生产发布权） ----------------
with db._lock:
    db._db.executescript("""
        CREATE TABLE IF NOT EXISTS staff_scopes (
            name TEXT PRIMARY KEY, spec TEXT NOT NULL, updated_by TEXT, updated_at TEXT
        );
    """)

SCOPE_KEYS = ("scenarios", "environments", "operations", "production_release", "platforms")
ENVIRONMENTS = ("development", "test", "staging", "production")


def _is_read(perm: str) -> bool:
    return perm == "view" or perm.endswith(".read") or perm in ("audit.view", "rules.registry")


def get_scope(name: str) -> dict | None:
    import json
    r = db.one("SELECT spec FROM staff_scopes WHERE name=?", (name,))
    return json.loads(r["spec"]) if r else None


def scopes() -> list[dict]:
    import json
    return [{**r, "spec": json.loads(r["spec"])} for r in db.q("SELECT * FROM staff_scopes ORDER BY name")]


def set_scope(name: str, spec: dict | None, actor: str) -> dict | None:
    """spec 为空 = 删除范围限制（回到只按角色授权）。管理员不受范围限制。"""
    import json
    if name not in staff_table():
        raise ValueError("账号不存在")
    if spec is None:
        db.x("DELETE FROM staff_scopes WHERE name=?", (name,))
        return None
    bad = set(spec) - set(SCOPE_KEYS)
    if bad:
        raise ValueError(f"不认识的范围项：{'、'.join(sorted(bad))}")
    for k in ("scenarios", "environments", "operations"):
        if k in spec and not (isinstance(spec[k], list) and all(isinstance(x, str) and x for x in spec[k])):
            raise ValueError(f"{k} 须为字符串列表")
    if not set(spec.get("environments", [])) <= set(ENVIRONMENTS):
        raise ValueError(f"环境只能是 {'/'.join(ENVIRONMENTS)}")
    if "production_release" in spec and not isinstance(spec["production_release"], bool):
        raise ValueError("production_release 须为布尔值")
    if "platforms" in spec:
        from . import platforms as _p
        if not (isinstance(spec["platforms"], list) and spec["platforms"] and all(isinstance(x, str) and _p.get(x) for x in spec["platforms"])):
            raise ValueError("platforms 须为已存在的业务平台 ID 列表（不能为空列表）")
    db.x("""INSERT INTO staff_scopes(name,spec,updated_by,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(name) DO UPDATE SET spec=excluded.spec, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
         (name, json.dumps(spec, ensure_ascii=False), actor, db.now()))
    return spec


def scope_denies(staff: dict, perm: str) -> str:
    """返回拒绝原因；空字符串表示允许。只收紧，不放宽角色权限。"""
    from . import config
    if staff.get("role") == "admin":
        return ""
    sc = get_scope(staff["name"])
    if not sc:
        return ""
    if _is_read(perm):
        return ""
    envs = sc.get("environments")
    if envs and config.APP_ENV not in envs:
        return f"数据范围限制：你在当前环境（{config.APP_ENV}）只能查看"
    ops = sc.get("operations")
    if ops and perm.split(".")[0] not in ops:
        return f"数据范围限制：不允许的操作类型 {perm.split('.')[0]}"
    if perm == "release.production" and sc.get("production_release") is False:
        return "数据范围限制：没有生产发布权"
    return ""


def staff_platforms(staff: dict) -> list[str] | None:
    """V2.1：员工可访问的业务平台；None = 不限（管理员或没有设置平台范围）。"""
    if staff.get("role") == "admin":
        return None
    return (get_scope(staff["name"]) or {}).get("platforms") or None


def platform_allowed(staff: dict, platform: str | None) -> bool:
    ps = staff_platforms(staff)
    return ps is None or (platform or "default") in ps


def object_platform(kind: str, object_id: int) -> str | None:
    if kind == "case":
        r = db.one("SELECT platform_id p FROM cases WHERE id=?", (object_id,))
    elif kind == "ticket":
        r = db.one("SELECT u.platform_id p FROM tickets t LEFT JOIN users u ON u.id=t.user_id WHERE t.id=?", (object_id,))
    elif kind == "session":
        r = db.one("SELECT u.platform_id p FROM sessions s LEFT JOIN users u ON u.id=s.user_id WHERE s.id=?", (object_id,))
    else:
        return None
    return (r or {}).get("p") or ("default" if r else None)


def scenario_allowed(staff: dict, scenario: str | None) -> bool:
    if staff.get("role") == "admin":
        return True
    sc = get_scope(staff["name"]) or {}
    return not sc.get("scenarios") or (scenario or "") in sc["scenarios"]
