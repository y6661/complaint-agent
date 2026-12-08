"""V2.1 P4：第三方业务系统适配器。

一个业务平台用哪种方式把数据交给我们：
- local          只有默认平台用：数据就在本服务的模拟论坛表里（演示 / 小程序论坛）。
- pushed         平台主动推送：调用 POST /v1/events（签名 + 幂等）。推荐方式，我们不需要访问对方系统。
- http_readonly  我们定时（或手动）从平台的只读接口拉取事件：
                 GET {base_url}/events?cursor=&limit= → {"items": [{event_id, type, data}, ...], "next_cursor": "..."}
                 事件格式与推送完全相同，走同一套校验、幂等与隔离逻辑。

只读适配器的安全边界（沿用 ingest.ReadOnlyHttpConnector 的做法）：
- 只发 GET，只允许 /events 一个路径，不跟随重定向；
- 必须 https（开发 / 测试环境允许本机 http）；
- 访问令牌只从环境变量读取（配置里只写变量名 token_env），不落库、不进审计、不回显；
- 默认不定时拉取（poll_minutes=0），需要管理员显式开启。
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from . import config, db

KINDS = ("local", "pushed", "http_readonly")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
ALLOWED_PATHS = ("/events",)

with db._lock:
    db._db.executescript("""
CREATE TABLE IF NOT EXISTS adapter_state (
  platform_id TEXT PRIMARY KEY, cursor TEXT DEFAULT '', last_run TEXT DEFAULT '', last_ok TEXT DEFAULT '',
  last_error TEXT DEFAULT '', pulled INTEGER DEFAULT 0, rejected INTEGER DEFAULT 0
);""")
    db._db.commit()
db.add_columns("adapter_state", {"cursor_version": "INTEGER NOT NULL DEFAULT 0"})


def _check_url(url: str):
    u = urllib.parse.urlparse(url or "")
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if u.scheme == "https" and u.hostname:
        return
    if u.scheme == "http" and local and config.APP_ENV in ("development", "test"):
        return
    raise ValueError("只读接口地址必须是 https（开发 / 测试环境允许本机 http）")


def validate_config(kind: str, cfg: dict):
    if kind not in KINDS:
        raise ValueError("适配器只能是：" + "/".join(KINDS))
    if not isinstance(cfg, dict):
        raise ValueError("适配器配置须为对象")
    if kind == "http_readonly":
        bad = set(cfg) - {"base_url", "token_env", "poll_minutes", "page_limit"}
        if bad:
            raise ValueError("不认识的配置项：" + "、".join(sorted(bad)))
        _check_url(cfg.get("base_url", ""))
        if "?" in cfg["base_url"] or "#" in cfg["base_url"]:
            raise ValueError("base_url 不能带查询参数（令牌请用 token_env 指定的环境变量）")
        if cfg.get("token_env") and not ENV_RE.match(cfg["token_env"]):
            raise ValueError("token_env 是环境变量名（大写字母、数字、下划线），不是令牌本身")
        pm = cfg.get("poll_minutes", 0)
        if not isinstance(pm, int) or not 0 <= pm <= 1440:
            raise ValueError("poll_minutes 须为 0–1440 的整数（0 = 不定时拉取）")
        pl = cfg.get("page_limit", 100)
        if not isinstance(pl, int) or not 1 <= pl <= 200:
            raise ValueError("page_limit 须为 1–200 的整数")
    elif cfg:
        raise ValueError(f"{kind} 适配器没有配置项")


class ReadOnlyEventSource:
    """只读拉取。transport(url, headers) -> dict 可注入（测试用）。"""

    def __init__(self, cfg: dict, transport=None):
        validate_config("http_readonly", cfg)
        self.base = cfg["base_url"].rstrip("/")
        self.limit = int(cfg.get("page_limit", 100))
        self._token = config.env(cfg["token_env"]) if cfg.get("token_env") else ""
        self._transport = transport or self._urllib

    @staticmethod
    def _urllib(url: str, headers: dict) -> dict:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None  # 不跟随重定向
        opener = urllib.request.build_opener(NoRedirect)
        req = urllib.request.Request(url, headers=headers, method="GET")
        with opener.open(req, timeout=20) as resp:  # noqa: S310 - 地址来自管理员配置并已校验
            return json.loads(resp.read(5 * 1024 * 1024).decode("utf-8"))

    def get(self, path: str, params: dict) -> dict:
        if path not in ALLOWED_PATHS:
            raise PermissionError(f"只读适配器不允许访问 {path}")
        url = self.base + path + "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        return self._transport(url, headers)

    def request(self, method: str, path: str, **kw):
        if method.upper() != "GET":
            raise PermissionError("只读适配器禁止 " + method.upper())
        return self.get(path, kw.get("params") or {})


def state(pid: str) -> dict:
    return db.one("""SELECT platform_id, cursor, last_run, last_ok, last_error, pulled, rejected
                     FROM adapter_state WHERE platform_id=?""", (pid,)) or {"platform_id": pid, "cursor": "", "pulled": 0}


def sync(pid: str, actor: str = "system:adapter", transport=None, max_pages: int = 20) -> dict:
    """永久拒收的事件留痕；临时失败保留原页游标，让幂等处理接管重试。"""
    from fastapi import HTTPException

    from . import events_api, platforms, rules
    p = platforms.get(pid)
    if not p or p["adapter"] != "http_readonly":
        raise ValueError("该平台不是只读拉取适配器")
    if p["status"] != "active":
        raise ValueError("平台已停用")
    src = ReadOnlyEventSource(p["config"], transport)
    db.x("INSERT INTO adapter_state(platform_id) VALUES(?) ON CONFLICT(platform_id) DO NOTHING", (pid,))
    saved = db.one("SELECT cursor, cursor_version FROM adapter_state WHERE platform_id=?", (pid,))
    cursor, version = saved["cursor"] or "", saved["cursor_version"]
    out = {"pulled": 0, "duplicates": 0, "rejected": 0, "errors": []}
    try:
        for _ in range(max_pages):
            page = src.get("/events", {"cursor": cursor, "limit": src.limit})
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list) or len(items) > src.limit:
                raise ValueError("items 格式或页大小不合法")
            nxt = page.get("next_cursor")
            if nxt is None:
                nxt = ""
            if not isinstance(nxt, str) or len(nxt) > 500 or (nxt and nxt == cursor):
                raise ValueError("next_cursor 不合法或未前进")
            if not items and not nxt:
                break
            for ev in items:
                try:
                    r = events_api.process(pid, ev)
                    out["duplicates" if r.get("idempotent") else "pulled"] += 1
                except HTTPException as e:
                    if e.status_code in (408, 429) or e.status_code >= 500:
                        raise
                    out["rejected"] += 1
                    if len(out["errors"]) < 20:
                        out["errors"].append({"event_id": str(ev.get("event_id", ""))[:64] if isinstance(ev, dict) else "",
                                              "error": str(e.detail)[:200]})
            # Cursors are opaque and may even return to "". Compare a version
            # so an overlapping run cannot replace newer progress.
            if not db.xc("""UPDATE adapter_state SET cursor=?, cursor_version=cursor_version+1
                            WHERE platform_id=? AND cursor_version=?""", (nxt, pid, version)):
                break
            cursor, version = nxt, version + 1
            if not cursor:
                break
        now = db.now()
        db.x("""UPDATE adapter_state SET last_run=?, last_ok=?, last_error=''
                WHERE platform_id=? AND cursor_version=?""", (now, now, pid, version))
    except Exception as e:  # noqa: BLE001 - 网络 / 格式错误：记录后返回，下次从同一游标继续
        db.x("""UPDATE adapter_state SET last_run=?, last_error=?
                WHERE platform_id=? AND cursor_version=?""", (db.now(), type(e).__name__, pid, version))
        out["errors"].append({"error": type(e).__name__})
    db.x("UPDATE adapter_state SET pulled=pulled+?, rejected=rejected+? WHERE platform_id=?",
         (out["pulled"], out["rejected"], pid))
    rules.audit(0, actor, "只读适配器拉取", {k: v for k, v in out.items() if k != "errors"}, platform=pid)
    return out


def due() -> list[str]:
    """到了拉取时间的只读平台（poll_minutes>0）。"""
    import datetime as dt

    from . import platforms
    out = []
    for p in platforms.listing():
        pm = int((p.get("config") or {}).get("poll_minutes") or 0)
        if p["adapter"] != "http_readonly" or p["status"] != "active" or pm <= 0:
            continue
        last = state(p["id"]).get("last_run") or ""
        if not last or dt.datetime.now() - dt.datetime.strptime(last, "%Y-%m-%d %H:%M:%S") >= dt.timedelta(minutes=pm):
            out.append(p["id"])
    return out
