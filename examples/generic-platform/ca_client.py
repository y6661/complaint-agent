"""Complaint Agent 业务平台接入参考客户端（只用 Python 标准库）。

业务平台的后端用它：
1. 给自己的终端用户签发登录令牌（用户令牌密钥）；
2. 把用户、内容、私信、举报、申诉推给我们（事件密钥签名，event_id 幂等，可放心重试）；
3. 查询案件状态与处理建议；
4. 拉取并确认回推消息，或者校验我们 POST 到你们回调地址的签名。

我们只给「建议」：payload 里 external_write 永远是 false，是否在你们系统里删帖 / 禁言由你们自己决定。

用法示例见 README.md。两个密钥在后台「业务平台」创建或轮换时只显示一次，请放在你们服务器的配置里，不要放进前端或客户端。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request


def issue_user_token(platform_id: str, user_id: str, user_token_secret: str, ttl: int = 3600) -> str:
    """终端用户的登录令牌，有效期最长 24 小时。前端拿它调用 POST /api/login {"platform_token": ...}。"""
    now = int(time.time())
    payload = base64.urlsafe_b64encode(json.dumps({"p": platform_id, "sub": user_id, "iat": now, "exp": now + min(ttl, 86400)},
                                                  separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(user_token_secret.encode(), f"pt1.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"pt1.{payload}.{mac}"


def sign(events_secret: str, ts: str, method: str, path: str, body: bytes) -> str:
    return hmac.new(events_secret.encode(), f"{ts}.{method.upper()} {path}\n".encode() + body, hashlib.sha256).hexdigest()


def verify_callback(events_secret: str, headers: dict, body: bytes, max_skew: int = 300) -> bool:
    """校验我们推到你们回调地址的消息：签名 = HMAC(事件密钥, "<时间戳>.<原始正文>")。"""
    h = {k.lower(): v for k, v in headers.items()}
    ts = h.get("x-ca-timestamp", "")
    if not 1 <= len(ts) <= 12 or not ts.isascii() or not ts.isdigit() or abs(int(ts) - int(time.time())) > max_skew:
        return False
    good = hmac.new(events_secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, h.get("x-ca-signature", ""))


class Client:
    def __init__(self, base_url: str, platform_id: str, events_secret: str, timeout: int = 10, transport=None):
        self.base = base_url.rstrip("/")
        self.pid = platform_id
        self.secret = events_secret
        self.timeout = timeout
        self._transport = transport  # transport(method, url, headers, body) -> (status, dict)，测试用

    def _call(self, method: str, path: str, body: dict | None = None):
        raw = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-CA-Platform": self.pid, "X-CA-Timestamp": ts,
                   "X-CA-Signature": sign(self.secret, ts, method, path, raw)}
        if self._transport:
            return self._transport(method, self.base + path, headers, raw)
        req = urllib.request.Request(self.base + path, data=raw if method == "POST" else None, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 - 地址由接入方配置
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")

    def event(self, event_id: str, type_: str, data: dict):
        """event_id 是你们自己的唯一编号；网络失败时用同一个 event_id 重试，不会重复建案。"""
        return self._call("POST", "/v1/events", {"event_id": event_id, "type": type_, "data": data})

    def upsert_user(self, event_id: str, user_id: str, nickname: str = "", joined: str = "", level: int = 0):
        return self.event(event_id, "user.upsert", {"id": user_id, "nickname": nickname, "joined": joined, "level": level})

    def upsert_content(self, event_id: str, content_id: str, author: str, content: str, kind: str = "post", parent: str = "",
                       created_at: str = "", board: str = "", title: str = ""):
        return self.event(event_id, "content.upsert", {"id": content_id, "kind": kind, "author": author, "content": content,
                                                       "parent": parent, "created_at": created_at, "board": board, "title": title})

    def upsert_message(self, event_id: str, message_id: str, sender: str, receiver: str, content: str, created_at: str = ""):
        return self.event(event_id, "message.upsert", {"id": message_id, "sender": sender, "receiver": receiver,
                                                       "content": content, "created_at": created_at})

    def report(self, event_id: str, reporter: str, target_kind: str, target_id: str, reason: str, scenario: str = ""):
        return self.event(event_id, "report.created", {"reporter": reporter, "target": {"kind": target_kind, "id": target_id},
                                                       "reason": reason, "scenario": scenario})

    def appeal(self, event_id: str, case_no: str, appellant: str, reason: str):
        return self.event(event_id, "appeal.created", {"case_no": case_no, "appellant": appellant, "reason": reason})

    def case(self, case_no: str):
        return self._call("GET", "/v1/cases/" + urllib.parse.quote(case_no))

    def pull(self, limit: int = 50):
        return self._call("GET", f"/v1/outbox?limit={int(limit)}")

    def ack(self, ids: list[int]):
        return self._call("POST", "/v1/outbox/ack", {"ids": ids})
