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


def open_session(staff: dict, peer: str, secret: bytes, old_token: str = "") -> str:
    now = int(time.time())
    new_token = secrets.token_urlsafe(32)
    with _LOCK:
        _ATTEMPTS.pop(peer, None)
    close_session(old_token)
    db.x("DELETE FROM staff_sessions WHERE expires_at<=?", (now,))
    db.x("INSERT INTO staff_sessions VALUES(?,?,?,?)", (digest(new_token), staff["name"], _tag(staff, secret), now + STAFF_TTL))
    return new_token


def close_session(token: str):
    if token:
        db.x("DELETE FROM staff_sessions WHERE token_hash=?", (digest(token),))


def session_staff(token: str, secret: bytes) -> dict | None:
    if not token:
        return None
    row = db.one("SELECT name,credential_tag FROM staff_sessions WHERE token_hash=? AND expires_at>?",
                 (digest(token), int(time.time())))
    staff = staff_table().get(row["name"]) if row else None
    return staff if staff and hmac.compare_digest(row["credential_tag"], _tag(staff, secret)) else None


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


def assigned_filter(staff: dict, kind: str, id_column: str) -> tuple[str, tuple]:
    if staff["role"] == "admin":
        return "1=1", ()
    return f"{id_column} IN (SELECT object_id FROM staff_assignments WHERE kind=? AND name=?)", (kind, staff["name"])
