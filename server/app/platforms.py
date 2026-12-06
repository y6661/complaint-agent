"""V2.1：业务平台（租户）与通用身份认证。

一个部署可以接入多个业务平台。每个平台有自己的用户、内容、举报、案件，互相之间逻辑隔离（单库 + platform_id）。
现有的微信小程序论坛是默认平台 default，旧数据全部属于它，编号和行为都不变。

身份认证（解除核心服务对微信登录的强制依赖）：
- wechat：小程序 code → 微信 jscode2session（只有配置了 WX_APPID / WX_SECRET 才启用），用户 ID wx_<openid>，属于 default 平台。
- platform_token：业务平台的后端用本平台的「用户令牌密钥」签发短期令牌，终端用户拿令牌换会话。
  格式 pt1.<base64url(JSON)>.<hex HMAC-SHA256>，JSON = {"p": 平台, "sub": 外部用户 ID, "iat": 秒, "exp": 秒}，
  有效期不超过 24 小时。用户 ID p:<平台>:<sub>。
- dev：只在 APP_ENV=development 且没有配置微信时可用（设备 ID），属于 default 平台。

平台密钥不落库：由服务器主密钥（data/secret.key）+ 平台 ID + 密钥版本 + 用途派生，只在创建或轮换时显示一次；
轮换 = 版本号 +1，旧密钥立即失效。事件 API 的签名密钥（用途 events）和用户令牌密钥（用途 user_token）分开。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time

from . import config, db

DEFAULT = "default"
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
SUB_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
PURPOSES = ("user_token", "events")
MAX_TOKEN_TTL = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS platforms (
  id TEXT PRIMARY KEY, name TEXT, status TEXT DEFAULT 'active', key_version INTEGER DEFAULT 1,
  callback_url TEXT DEFAULT '', adapter TEXT DEFAULT 'pushed', config TEXT DEFAULT '{}',
  created_by TEXT, created_at TEXT, updated_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
if not db.one("SELECT 1 FROM platforms WHERE id=?", (DEFAULT,)):
    db.x("""INSERT INTO platforms(id,name,status,adapter,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)""",
         (DEFAULT, config.COMMUNITY_NAME or "默认平台", "active", "local", "system", db.now(), db.now()))


def server_secret() -> bytes:
    f = config.DATA_DIR / "secret.key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
    return f.read_text().strip().encode()


def get(pid: str) -> dict | None:
    r = db.one("SELECT * FROM platforms WHERE id=?", (pid,))
    if r:
        r["config"] = json.loads(r["config"] or "{}")
    return r


def listing() -> list[dict]:
    return [get(r["id"]) for r in db.q("SELECT id FROM platforms ORDER BY created_at, id")]


def active_ids() -> list[str]:
    return [r["id"] for r in db.q("SELECT id FROM platforms WHERE status='active' ORDER BY id")]


def _derive(pid: str, version: int, purpose: str) -> str:
    if purpose not in PURPOSES:
        raise ValueError("unknown purpose")
    return hmac.new(server_secret(), f"platform|{pid}|{version}|{purpose}".encode(), hashlib.sha256).hexdigest()


def secret(pid: str, purpose: str) -> str:
    p = get(pid)
    if not p:
        raise ValueError("平台不存在")
    return _derive(pid, p["key_version"], purpose)


def _keys(pid: str) -> dict:
    return {"user_token_secret": secret(pid, "user_token"), "events_secret": secret(pid, "events"),
            "note": "密钥只显示这一次，请保存到业务平台的服务器配置里；丢失后只能轮换"}


def create(pid: str, name: str, actor: str, callback_url: str = "", adapter: str = "pushed") -> dict:
    if not ID_RE.match(pid or ""):
        raise ValueError("平台 ID：小写字母开头，2–32 位小写字母、数字、- 或 _")
    if get(pid):
        raise ValueError("平台 ID 已存在")
    if not (name or "").strip():
        raise ValueError("需要平台名称")
    _check_callback(callback_url)
    from . import adapters
    if adapter not in adapters.KINDS or adapter == "local":
        raise ValueError("新平台的适配器只能是 pushed 或 http_readonly（local 只属于默认平台）")
    if adapter == "http_readonly":
        raise ValueError("只读拉取平台请先用 pushed 创建，再在修改里同时设置 adapter 和 config（含 base_url）")
    db.x("""INSERT INTO platforms(id,name,status,callback_url,adapter,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
         (pid, name.strip()[:60], "active", callback_url, adapter, actor, db.now(), db.now()))
    _audit(actor, "创建业务平台", {"platform": pid, "name": name, "adapter": adapter})
    return {**get(pid), "keys": _keys(pid)}


def rotate(pid: str, actor: str) -> dict:
    if not get(pid):
        raise ValueError("平台不存在")
    db.x("UPDATE platforms SET key_version=key_version+1, updated_at=? WHERE id=?", (db.now(), pid))
    _audit(actor, "轮换平台密钥", {"platform": pid, "key_version": get(pid)["key_version"]})
    return {**get(pid), "keys": _keys(pid)}


def update(pid: str, actor: str, *, name: str | None = None, status: str | None = None, callback_url: str | None = None,
           adapter: str | None = None, config_: dict | None = None) -> dict:
    p = get(pid)
    if not p:
        raise ValueError("平台不存在")
    ch = {}
    if name is not None:
        ch["name"] = name.strip()[:60] or p["name"]
    if status is not None:
        if status not in ("active", "disabled"):
            raise ValueError("状态只能是 active / disabled")
        ch["status"] = status
    if callback_url is not None:
        _check_callback(callback_url)
        ch["callback_url"] = callback_url
    from . import adapters
    if adapter is not None:
        if adapter not in adapters.KINDS or (adapter == "local") != (pid == DEFAULT):
            raise ValueError("适配器不合法（local 只属于默认平台）")
        ch["adapter"] = adapter
    if adapter is not None or config_ is not None:
        cfg = config_ if config_ is not None else p["config"]
        adapters.validate_config(adapter or p["adapter"], cfg)
        ch["config"] = json.dumps(cfg, ensure_ascii=False)
    if ch:
        ch["updated_at"] = db.now()
        db.x(f"UPDATE platforms SET {', '.join(k + '=?' for k in ch)} WHERE id=?", (*ch.values(), pid))
        _audit(actor, "修改业务平台", {"platform": pid, "changed": sorted(k for k in ch if k != "updated_at")})
    return get(pid)


def _check_callback(url: str):
    if not url:
        return
    if len(url) > 500 or not re.match(r"^https://[^\s/?#]+(/[^\s]*)?$", url):
        if not (config.APP_ENV in ("development", "test") and re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?(/[^\s]*)?$", url)):
            raise ValueError("回调地址必须是 https（开发 / 测试环境允许本机 http）")
    if "?" in url and re.search(r"(key|token|secret|sig)=", url, re.I):
        raise ValueError("回调地址里不能带密钥，签名由我们用平台密钥生成")


def _audit(actor: str, action: str, detail: dict):
    from . import rules
    rules.audit(0, actor, action, detail, platform=detail.get("platform", ""))


# ---------------- 身份 ----------------
def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_user_token(pid: str, sub: str, ttl: int = 3600, now: int | None = None, key: str | None = None) -> str:
    """业务平台后端签发用户令牌的参考实现（我们的 SDK / 测试 / 演示用）。"""
    now = int(now or time.time())
    payload = base64.urlsafe_b64encode(json.dumps({"p": pid, "sub": sub, "iat": now, "exp": now + ttl},
                                                  separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new((key or secret(pid, "user_token")).encode(), f"pt1.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"pt1.{payload}.{mac}"


def verify_user_token(token: str) -> tuple[str, str]:
    """返回 (平台, 外部用户 ID)；任何问题都抛 ValueError（调用方统一回 401，不区分原因）。"""
    if not isinstance(token, str) or len(token) > 2048 or token.count(".") != 2 or not token.startswith("pt1."):
        raise ValueError("格式")
    _, payload, mac = token.split(".")
    data = json.loads(_b64d(payload))
    pid, sub, iat, exp = data.get("p"), data.get("sub"), data.get("iat"), data.get("exp")
    if not (isinstance(pid, str) and isinstance(sub, str) and isinstance(iat, int) and isinstance(exp, int)):
        raise ValueError("字段")
    p = get(pid)
    if not p or p["status"] != "active" or not SUB_RE.match(sub):
        raise ValueError("平台")
    now = int(time.time())
    if exp <= now or exp - iat > MAX_TOKEN_TTL or iat > now + 300:
        raise ValueError("时间")
    good = hmac.new(secret(pid, "user_token").encode(), f"pt1.{payload}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, mac):
        raise ValueError("签名")
    return pid, sub


def uid_for(pid: str, sub: str) -> str:
    return f"p:{pid}:{sub}"


def platform_of_uid(uid: str) -> str:
    if uid.startswith("p:"):
        return uid.split(":", 2)[1]
    return DEFAULT


def ext_of_uid(uid: str) -> str:
    return uid.split(":", 2)[2] if uid.startswith("p:") else uid


# ---------------- 命名空间（逻辑隔离的关键） ----------------
def ns(pid: str, ext: str) -> str:
    """平台内的外部编号 → 系统内编号。默认平台不加前缀（旧数据不变），其他平台加「平台:」前缀，
    所以不同平台的同名用户 / 同号内容在库里永远是不同的记录，按编号查询不会串到别的平台。"""
    ext = str(ext or "").strip()
    if not ext:
        return ""
    return ext if pid == DEFAULT else f"{pid}:{ext}"


def strip_ns(pid: str, sid: str) -> str:
    return sid if pid == DEFAULT or not sid.startswith(pid + ":") else sid[len(pid) + 1:]


def platform_of_ns(sid: str) -> str:
    head = (sid or "").split(":", 1)[0]
    return head if ":" in (sid or "") and ID_RE.match(head) and get(head) else DEFAULT


def login_methods() -> list[str]:
    out = []
    if config.WX_APPID and config.WX_SECRET:
        out.append("wechat")
    if db.one("SELECT 1 FROM platforms WHERE status='active' AND id!=?", (DEFAULT,)):
        out.append("platform_token")
    if config.DEV_LOGIN:
        out.append("dev")
    return out
