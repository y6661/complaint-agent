"""V2.1 P3：回推队列（我们 → 业务平台）。

只推「建议」和「通知」，不直接改业务平台的数据（external_write 永远是 false）：
- case.recommendation：人工确认后的处理建议（规则、处罚档位、证据编号），由业务平台自己决定是否执行；
- case.status：案件状态变化（已受理 / 待人工 / 已结案），给业务平台展示进度；
- user.notify：要转给终端用户的站内信（我们没有该平台的站内信通道）。

投递：POST 到平台的 callback_url，签名头与事件接口一致（X-CA-Platform / X-CA-Timestamp / X-CA-Signature，
HMAC-SHA256(events 密钥, "<时间戳>.<正文>")）。失败按 1、5、30、120、720 分钟退避，6 次后进入 dead，可人工重投。
没有配置 callback_url 的平台：消息留在队列里，平台可以用 GET /v1/outbox 拉取（同样签名鉴权）并确认。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS platform_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, platform_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
  status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, next_at TEXT, last_error TEXT DEFAULT '',
  created_at TEXT, sent_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON platform_outbox(platform_id, status, next_at);
-- Repair rows from older versions: only a successful delivery or ACK sets sent_at.
UPDATE platform_outbox SET status='sent', last_error=''
 WHERE status IN ('pending','failed','dead') AND sent_at<>'';
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

KINDS = ("case.recommendation", "case.status", "user.notify")
BACKOFF_MIN = (1, 5, 30, 120, 720)
MAX_ATTEMPTS = 6


def enqueue(pid: str, kind: str, payload: dict) -> int:
    if kind not in KINDS:
        raise ValueError("unknown outbox kind")
    return db.x("INSERT INTO platform_outbox(platform_id,kind,payload,status,next_at,created_at) VALUES(?,?,?,?,?,?)",
                (pid, kind, json.dumps({**payload, "external_write": False}, ensure_ascii=False), "pending", db.now(), db.now()))


def _row(r: dict) -> dict:
    return {**r, "payload": json.loads(r["payload"])}


def listing(pid: str = "", status: str = "", limit: int = 200) -> list[dict]:
    sql, args = "SELECT * FROM platform_outbox WHERE 1=1", []
    if pid:
        sql += " AND platform_id=?"
        args.append(pid)
    if status:
        sql += " AND status=?"
        args.append(status)
    return [_row(r) for r in db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]


def pull(pid: str, limit: int = 50) -> list[dict]:
    """平台主动拉取（没有回调地址时）。只返回本平台的待投递消息。"""
    rows = db.q("SELECT * FROM platform_outbox WHERE platform_id=? AND status IN ('pending','failed') ORDER BY id LIMIT ?",
                (pid, max(1, min(limit, 200))))
    return [{"id": r["id"], "kind": r["kind"], "payload": json.loads(r["payload"]), "created_at": r["created_at"]} for r in rows]


def ack(pid: str, ids: list[int]) -> int:
    n = 0
    for i in ids[:500]:
        n += db.xc("""UPDATE platform_outbox SET status='sent', sent_at=?, last_error=''
                      WHERE id=? AND platform_id=? AND status!='sent'""", (db.now(), int(i), pid))
    return n


def sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def _later(minutes: int) -> str:
    import datetime as dt
    return (dt.datetime.now() + dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def deliver_due(limit: int = 50, post=None) -> dict:
    """投递到期消息。post(url, body, headers) -> 状态码，测试时可替换；默认用 httpx，超时 5 秒。"""
    from . import platforms
    out = {"sent": 0, "failed": 0, "dead": 0, "skipped_no_callback": 0}
    rows = db.q("""SELECT o.*, p.callback_url, p.status pstatus FROM platform_outbox o JOIN platforms p ON p.id=o.platform_id
                   WHERE o.status IN ('pending','failed') AND o.next_at<=? ORDER BY o.id LIMIT ?""", (db.now(), limit))
    for r in rows:
        if not r["callback_url"] or r["pstatus"] != "active":
            out["skipped_no_callback"] += 1
            continue
        body = json.dumps({"id": r["id"], "kind": r["kind"], "payload": json.loads(r["payload"]), "created_at": r["created_at"]},
                          ensure_ascii=False, separators=(",", ":")).encode()
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-CA-Platform": r["platform_id"], "X-CA-Timestamp": ts,
                   "X-CA-Signature": sign(platforms.secret(r["platform_id"], "events"), ts, body)}
        try:
            code = (post or _post)(r["callback_url"], body, headers)
            ok, err = 200 <= int(code) < 300, f"HTTP {code}"
        except Exception as e:  # noqa: BLE001 - 网络错误一律记为失败重试
            ok, err = False, type(e).__name__
        # A late response may only update the attempt it started. ACK and manual retry
        # can change the row while the callback is in flight.
        n = r["attempts"] + 1
        sent_at, next_at = r["sent_at"], r["next_at"]
        if ok:
            status, sent_at, err = "sent", db.now(), ""
        elif n >= MAX_ATTEMPTS:
            status = "dead"
        else:
            status = "failed"
            next_at = _later(BACKOFF_MIN[n - 1])
        out[status] += db.xc("""UPDATE platform_outbox SET status=?, attempts=?, last_error=?, sent_at=?, next_at=?
                                WHERE id=? AND status=? AND attempts=?""",
                             (status, n, err, sent_at, next_at, r["id"], r["status"], r["attempts"]))
    return out


def _post(url: str, body: bytes, headers: dict) -> int:
    import httpx
    with httpx.Client(timeout=5, follow_redirects=False) as c:
        return c.post(url, content=body, headers=headers).status_code


def retry(oid: int, actor: str) -> dict:
    if not db.xc("""UPDATE platform_outbox SET status='pending', attempts=0, next_at=?, last_error=''
                    WHERE id=? AND status IN ('dead','failed')""", (db.now(), oid)):
        raise ValueError("只能重投失败或已放弃的消息")
    from . import rules
    r = db.one("SELECT * FROM platform_outbox WHERE id=?", (oid,))
    rules.audit(0, actor, "重投回推消息", {"id": oid}, platform=r["platform_id"])
    return _row(r)


def stats() -> list[dict]:
    return db.q("SELECT platform_id, status, COUNT(*) n FROM platform_outbox GROUP BY platform_id, status ORDER BY platform_id")
