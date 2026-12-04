"""论坛账号绑定：验证码发到论坛站内信，用户回填后才算绑定。

正式接入时，send_code 里的 community.notify 换成论坛真实的站内信/短信接口，
或者干脆改为论坛 OAuth 登录授权。
"""
from __future__ import annotations

import datetime as dt
import secrets

from . import community, db

db.x("""CREATE TABLE IF NOT EXISTS bind_codes (
  uid TEXT PRIMARY KEY, username TEXT, code TEXT, expires_at TEXT, attempts INTEGER DEFAULT 0, sent_at TEXT)""")

TTL_MIN, MAX_ATTEMPTS, RESEND_SEC = 10, 5, 60


def send_code(uid: str, username: str) -> str:
    u = community.find_user(username)
    if not u:
        return "论坛里没有这个用户名，请让用户核对。"
    old = db.one("SELECT sent_at FROM bind_codes WHERE uid=?", (uid,))
    if old and old["sent_at"] > (dt.datetime.now() - dt.timedelta(seconds=RESEND_SEC)).strftime("%Y-%m-%d %H:%M:%S"):
        return "验证码刚发过，请让用户先查看站内信，1 分钟后才能重发。"
    code = f"{secrets.randbelow(10**6):06d}"
    exp = (dt.datetime.now() + dt.timedelta(minutes=TTL_MIN)).strftime("%Y-%m-%d %H:%M:%S")
    db.x("INSERT OR REPLACE INTO bind_codes(uid,username,code,expires_at,attempts,sent_at) VALUES(?,?,?,?,0,?)",
         (uid, u["username"], code, exp, db.now()))
    community.notify(u["username"], f"【客服绑定验证码】{code}，{TTL_MIN} 分钟内有效。如果不是你本人操作，请忽略。")
    return (f"验证码已发到论坛账号 {u['username']} 的站内信（不会告诉你验证码内容）。"
            "请让用户登录论坛查看，并把 6 位验证码发过来。")


def verify(uid: str, code: str) -> str:
    r = db.one("SELECT * FROM bind_codes WHERE uid=?", (uid,))
    if not r:
        return "还没有发送过验证码，请先调用 bind_forum_account。"
    if r["expires_at"] < db.now():
        return "验证码已过期，请重新发送。"
    if r["attempts"] >= MAX_ATTEMPTS:
        return "错误次数太多，请重新发送验证码。"
    if not secrets.compare_digest((code or "").strip().encode(), r["code"].encode()):
        db.x("UPDATE bind_codes SET attempts=attempts+1 WHERE uid=?", (uid,))
        return "验证码不对，请让用户核对。"
    db.x("UPDATE users SET forum_uid=? WHERE id=?", (r["username"], uid))
    db.x("DELETE FROM bind_codes WHERE uid=?", (uid,))
    return f"验证通过，已绑定论坛账号 {r['username']}。"
