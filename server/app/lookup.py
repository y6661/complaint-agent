"""V2.2：平台实时回查（研判时按需调用业务平台的只读接口）。

业务平台不想把全部用户、内容、私信都推过来时，可以只推 report.created：
研判 Agent 用到哪条数据，就实时去平台的只读接口查哪条，查到的数据写入本地副本后，
仍然走原有的案件范围检查（investigator_tools.Scope）、证据核对和审计。没配置回查的平台行为不变。

平台需要提供的只读接口（都相对于数据源的 base_url，全部是 GET，返回 JSON）：

  资源 users
    GET /users/{id}                → {id, nickname?, joined?, level?}
    GET /users/{id}/contents?since= → {items: [内容]}            该用户最近发布的帖子和评论
    GET /users/{id}/violations     → {items: [{rule, penalty, note?, created_at?}]}   平台自己的历史处罚
  资源 contents
    GET /contents/{id}             → {id, kind: post|comment, author, content, created_at?, parent?, board?, title?,
                                      edits?: [{content, edited_at}]}
    GET /contents/{id}/thread      → {items: [内容]}            主帖和楼里的评论
  资源 messages
    GET /messages/{id}             → {id, sender, receiver, content, created_at?}
    GET /messages?user_a=&user_b=&since= → {items: [私信]}      两个用户之间的私信

  资源 rules_engine（V2.2.1，平台已有的规则引擎 / 审核模型）
    GET /moderation/contents/{id}  → {decision: violation|normal|uncertain, labels: [{label, score}]}
    GET /moderation/messages/{id}  → 同上
  资源 similar_cases（V2.2.1，平台已有的向量库 / 历史判例库）
    GET /similar-cases?content_id=|message_id=&limit= → {items: [{id?, excerpt, label?, decision, decided_at?, score?}]}

字段格式与 /v1/events 的 user.upsert / content.upsert / message.upsert 完全相同（复用同一套校验）。
一个平台可以配多个数据源（例如用户中心、内容服务、私信服务各一个，各用各的令牌），
每种资源只能归一个数据源。

安全边界：
- 只发 GET，只访问上面列出的路径模板，编号做 URL 编码，不跟随重定向，响应最多 1 MB；
- 必须 https（开发 / 测试环境允许本机 http）；
- 令牌只从环境变量读取（配置里只写变量名 token_env），不落库、不进审计、不交给大模型；
- 每次请求带 X-CA-Case（案件号）和 X-CA-Purpose: investigate，平台可以据此做自己的审计和授权；
- 每个案件最多 max_calls_per_case 次回查，每个平台每分钟最多 rate_per_minute 次；
- 回查失败不影响研判：工具退回本地已有数据，并在结果里注明；
- 每次回查写一条 lookup_calls 记录（平台、案件、数据源、路径模板、对象编号、结果、耗时），后台可查。
- 平台的历史处罚只作为研判参考返回给 Agent，不写入本系统的违规表，不影响处罚矩阵的违规次数。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, db, platforms  # noqa: F401 - 先建 platforms 表，再加 lookup 列

RESOURCES = ("users", "contents", "messages", "rules_engine", "similar_cases")
EXT_MODES = ("shadow", "active")
TRANSPORT = None  # 测试注入：默认传输函数
PATHS = {  # 路径模板白名单：模板 → 所属资源
    "/users/{id}": "users", "/users/{id}/contents": "users", "/users/{id}/violations": "users",
    "/contents/{id}": "contents", "/contents/{id}/thread": "contents",
    "/messages/{id}": "messages", "/messages": "messages",
    "/moderation/contents/{id}": "rules_engine", "/moderation/messages/{id}": "rules_engine",
    "/similar-cases": "similar_cases",
}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
MAX_BYTES = 1024 * 1024
MAX_ITEMS = 100

with db._lock:
    db._db.executescript("""
CREATE TABLE IF NOT EXISTS lookup_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, platform_id TEXT, case_no TEXT, source TEXT, path TEXT, object_id TEXT,
  ok INTEGER, status INTEGER DEFAULT 0, ms INTEGER DEFAULT 0, error TEXT DEFAULT '', created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_lookup_calls ON lookup_calls(platform_id, created_at);
""")
    db._db.commit()
db.add_columns("platforms", {"lookup": "TEXT DEFAULT '{}'"})

_rate_lock = threading.Lock()
_rate: dict[str, list[float]] = {}


# ---------------- 配置 ----------------
def validate(cfg: dict) -> dict:
    """校验并规整回查配置。空对象 = 不回查。"""
    from . import adapters
    if not isinstance(cfg, dict):
        raise ValueError("回查配置须为对象")
    if not cfg:
        return {}
    bad = set(cfg) - {"enabled", "sources", "timeout_s", "max_calls_per_case", "rate_per_minute", "external"}
    if bad:
        raise ValueError("不认识的回查配置项：" + "、".join(sorted(bad)))
    out = {"enabled": bool(cfg.get("enabled", True)), "sources": []}
    for k, lo, hi, default in (("timeout_s", 1, 30, 8), ("max_calls_per_case", 1, 200, 30), ("rate_per_minute", 1, 6000, 120)):
        v = cfg.get(k, default)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise ValueError(f"{k} 须为 {lo}–{hi} 的整数")
        out[k] = v
    sources = cfg.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 5:
        raise ValueError("sources 须为 1–5 个数据源")
    names, owned = set(), {}
    for s in sources:
        if not isinstance(s, dict):
            raise ValueError("数据源须为对象")
        extra = set(s) - {"name", "base_url", "token_env", "resources"}
        if extra:
            raise ValueError("数据源里不认识的配置项：" + "、".join(sorted(extra)))
        name = s.get("name", "")
        if not isinstance(name, str) or not NAME_RE.match(name) or name in names:
            raise ValueError("数据源 name：小写字母开头，最长 32 位，不能重复")
        names.add(name)
        url = s.get("base_url", "")
        if not isinstance(url, str):
            raise ValueError("base_url 须为字符串")
        try:
            adapters._check_url(url)
        except ValueError:
            raise ValueError("回查接口地址必须是 https（开发 / 测试环境允许本机 http）")
        if "?" in url or "#" in url:
            raise ValueError("base_url 不能带查询参数（令牌请用 token_env 指定的环境变量）")
        tok = s.get("token_env", "")
        if tok and (not isinstance(tok, str) or not ENV_RE.match(tok)):
            raise ValueError("token_env 是环境变量名（大写字母、数字、下划线），不是令牌本身")
        res = s.get("resources")
        if not isinstance(res, list) or not res or any(r not in RESOURCES for r in res):
            raise ValueError("resources 须为 " + " / ".join(RESOURCES) + " 中的一个或多个")
        for r in res:
            if r in owned:
                raise ValueError(f"资源 {r} 同时配置在 {owned[r]} 和 {name} 两个数据源里")
            owned[r] = name
        out["sources"].append({"name": name, "base_url": url.rstrip("/"), "token_env": tok, "resources": list(dict.fromkeys(res))})
    if "external" in cfg:
        out["external"] = _validate_external(cfg["external"])
    return out


def _validate_external(e) -> dict:
    """外部规则引擎 / 判例库的使用方式。
    mode: shadow（默认，只记录，不影响分流、不给 Agent 看）/ active（参与分流，Agent 能看到结论并能查平台判例）
    label_map: 平台标签 → 本系统规则编号；certain_threshold / clear_threshold: 判定「确定违规 / 确定正常」的分数线。"""
    from .rules import load_cfg
    if not isinstance(e, dict):
        raise ValueError("external 须为对象")
    bad = set(e) - {"mode", "label_map", "certain_threshold", "clear_threshold"}
    if bad:
        raise ValueError("external 里不认识的配置项：" + "、".join(sorted(bad)))
    mode = e.get("mode", "shadow")
    if mode not in EXT_MODES:
        raise ValueError("external.mode 只能是 shadow / active")
    lm = e.get("label_map", {})
    known = set(load_cfg().get("rules", {}))
    if not isinstance(lm, dict) or len(lm) > 200:
        raise ValueError("label_map 须为「平台标签 → 本系统规则编号」的对象")
    for k, v in lm.items():
        if not isinstance(k, str) or not 1 <= len(k) <= 60 or v not in known:
            raise ValueError(f"label_map 里 {k!r} 对应的规则编号不存在：{v!r}")
    ct, cl = e.get("certain_threshold", 0.95), e.get("clear_threshold", 0.05)
    for name, v in (("certain_threshold", ct), ("clear_threshold", cl)):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= 1:
            raise ValueError(f"{name} 须为 0–1 的数")
    if cl >= ct:
        raise ValueError("clear_threshold 须小于 certain_threshold")
    return {"mode": mode, "label_map": lm, "certain_threshold": float(ct), "clear_threshold": float(cl)}


def get_config(pid: str) -> dict:
    r = db.one("SELECT lookup FROM platforms WHERE id=?", (pid,))
    try:
        return json.loads((r or {}).get("lookup") or "{}")
    except ValueError:
        return {}


def set_config(pid: str, cfg: dict, actor: str) -> dict:
    from . import platforms, rules
    p = platforms.get(pid)
    if not p:
        raise ValueError("平台不存在")
    if pid == platforms.DEFAULT:
        raise ValueError("默认平台的数据就在本地，不需要回查")
    norm = validate(cfg)
    db.x("UPDATE platforms SET lookup=?, updated_at=? WHERE id=?", (json.dumps(norm, ensure_ascii=False), db.now(), pid))
    rules.audit(0, actor, "修改平台回查配置", {"platform": pid, "enabled": norm.get("enabled", False),
                                            "sources": [{k: s[k] for k in ("name", "base_url", "token_env", "resources")}
                                                        for s in norm.get("sources", [])]}, platform=pid)
    return norm


def recent_calls(pid: str = "", limit: int = 100) -> list[dict]:
    sql = "SELECT * FROM lookup_calls" + (" WHERE platform_id=?" if pid else "") + " ORDER BY id DESC LIMIT ?"
    return db.q(sql, ((pid, limit) if pid else (limit,)))


def stats() -> list[dict]:
    return db.q("""SELECT platform_id, COUNT(*) n, SUM(ok) ok, CAST(AVG(ms) AS INTEGER) avg_ms, MAX(created_at) last_at
                   FROM lookup_calls GROUP BY platform_id ORDER BY platform_id""")


# ---------------- 传输 ----------------
class LookupFailed(Exception):
    pass


def _urllib(url: str, headers: dict, timeout: int) -> tuple[int, object]:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None  # 不跟随重定向
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:  # noqa: S310 - 地址来自管理员配置并已校验
            raw = resp.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise LookupFailed("响应超过 1 MB")
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, None
        raise


def _allow(pid: str, per_minute: int) -> bool:
    now = time.time()
    with _rate_lock:
        q = [t for t in _rate.get(pid, []) if now - t < 60]
        if len(q) >= per_minute:
            _rate[pid] = q
            return False
        q.append(now)
        _rate[pid] = q
        return True


class Session:
    """一次研判的回查会话：同一对象只查一次，次数有上限，失败不抛出。
    transport(url, headers, timeout) -> (status, json) 可注入（测试用）。"""

    def __init__(self, pid: str, case_no: str, cfg: dict, transport=None):
        self.pid, self.case_no, self.cfg = pid, case_no, cfg
        self.transport = transport or _urllib
        self.calls = 0
        self.cache: dict[str, object] = {}
        self.failed = False  # 本次工具调用里有回查失败（由调用方在每次工具调用前清零）
        self.by_res = {r: s for s in cfg.get("sources", []) for r in s["resources"]}

    def has(self, resource: str) -> bool:
        return resource in self.by_res

    def get(self, tpl: str, oid: str = "", params: dict | None = None):
        """返回 JSON；对象不存在返回 None；失败返回 None 并标记 failed。"""
        res = PATHS.get(tpl)
        if not res:
            raise PermissionError(f"回查不允许访问 {tpl}")
        src = self.by_res.get(res)
        if not src:
            return None
        key = tpl + "|" + oid + "|" + json.dumps(params or {}, sort_keys=True)
        if key in self.cache:
            return self.cache[key]
        if self.calls >= self.cfg.get("max_calls_per_case", 30) or not _allow(self.pid, self.cfg.get("rate_per_minute", 120)):
            self.failed = True
            self._log(src, tpl, oid, False, 0, 0, "超过回查次数上限")
            return None
        self.calls += 1
        path = tpl.replace("{id}", urllib.parse.quote(oid, safe=""))
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
        url = src["base_url"] + path + ("?" + qs if qs else "")
        headers = {"Accept": "application/json", "X-CA-Platform": self.pid, "X-CA-Case": self.case_no,
                   "X-CA-Purpose": "investigate"}
        tok = config.env(src["token_env"]) if src.get("token_env") else ""
        if tok:
            headers["Authorization"] = "Bearer " + tok
        t0 = time.time()
        try:
            status, data = self.transport(url, headers, self.cfg.get("timeout_s", 8))
            ms = int((time.time() - t0) * 1000)
            if status == 404:
                self._log(src, tpl, oid, True, 404, ms, "")
                self.cache[key] = None
                return None
            if not isinstance(data, dict):
                raise LookupFailed("响应须为 JSON 对象")
            self._log(src, tpl, oid, True, status or 200, ms, "")
            self.cache[key] = data
            return data
        except Exception as e:  # noqa: BLE001 - 网络 / 格式错误：记录后退回本地数据
            self.failed = True
            self._log(src, tpl, oid, False, getattr(e, "code", 0) or 0, int((time.time() - t0) * 1000),
                      type(e).__name__ + ": " + str(e)[:160])
            return None

    def _log(self, src: dict, tpl: str, oid: str, ok: bool, status: int, ms: int, err: str):
        db.x("""INSERT INTO lookup_calls(platform_id,case_no,source,path,object_id,ok,status,ms,error,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (self.pid, self.case_no, src["name"], tpl, oid[:128], int(ok), status, ms, err, db.now()))

    @staticmethod
    def items(data) -> list[dict]:
        rows = (data or {}).get("items") if isinstance(data, dict) else None
        return [x for x in rows[:MAX_ITEMS] if isinstance(x, dict)] if isinstance(rows, list) else []


def session_for(case: dict, transport=None) -> Session | None:
    from . import platforms
    pid = case.get("platform_id") or platforms.DEFAULT
    if pid == platforms.DEFAULT:
        return None
    p = platforms.get(pid)
    cfg = get_config(pid)
    if not p or p["status"] != "active" or not cfg.get("enabled") or not cfg.get("sources"):
        return None
    return Session(pid, case.get("no", ""), cfg, transport or TRANSPORT)


# ---------------- 把查到的数据写进本地副本（复用事件接口的校验） ----------------
def _upsert(pid: str, typ: str, data: dict) -> bool:
    from . import events_api
    try:
        with db.transaction():
            events_api._handle(pid, typ, data)
        return True
    except Exception:  # noqa: BLE001 - 平台返回的单条数据不合格：跳过，不影响研判
        return False


def _ext(pid: str, sid: str) -> str:
    from . import platforms
    return platforms.strip_ns(pid, sid or "")


def ensure_user(s: Session | None, uname: str) -> bool:
    """确保本地有这个用户的资料。uname 是系统内编号（带平台前缀）。"""
    if not s or not s.has("users") or not uname:
        return False
    d = s.get("/users/{id}", _ext(s.pid, uname))
    if d:
        return _upsert(s.pid, "user.upsert", {**d, "id": _ext(s.pid, uname)})
    return False


def _content(s: Session, d: dict) -> str:
    """写入一条平台返回的内容（含编辑历史），返回系统内编号；不合格返回空串。"""
    from . import community as cm, platforms
    ext = str(d.get("id") or "")
    if not ext:
        return ""
    cid = platforms.ns(s.pid, ext)
    existed = cm.get_content(cid) is not None
    if not _upsert(s.pid, "content.upsert", d):
        return ""
    edits = d.get("edits")
    if not existed and isinstance(edits, list):
        for e in edits[:50]:
            if isinstance(e, dict) and isinstance(e.get("content"), str):
                db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)",
                     (cid, e["content"][:20000], str(e.get("edited_at") or "")[:19]))
    return cid


def ensure_content(s: Session | None, cid: str, with_parent: bool = True) -> bool:
    from . import community as cm
    if not s or not s.has("contents") or not cid:
        return False
    d = s.get("/contents/{id}", _ext(s.pid, cid))
    if not d:
        return False
    d = {**d, "id": _ext(s.pid, cid)}
    if not _content(s, d):
        return False
    c = cm.get_content(cid)
    if with_parent and c and c.get("parent_id") and not cm.get_content(c["parent_id"]):
        ensure_content(s, c["parent_id"], with_parent=False)  # 上一层帖子：范围检查和上下文都要用
    return True


def ensure_thread(s: Session | None, cid: str) -> bool:
    from . import community as cm
    if not s or not s.has("contents") or not cid:
        return False
    c = cm.get_content(cid)
    root = (c or {}).get("parent_id") or cid
    n = 0
    for d in Session.items(s.get("/contents/{id}/thread", _ext(s.pid, root))):
        n += bool(_content(s, d))
    return n > 0


def ensure_user_contents(s: Session | None, uname: str, since: str) -> bool:
    if not s or not s.has("users") or not uname:
        return False
    n = 0
    for d in Session.items(s.get("/users/{id}/contents", _ext(s.pid, uname), {"since": since})):
        n += bool(_content(s, d))
    return n > 0


def ensure_message(s: Session | None, mid: str) -> bool:
    if not s or not s.has("messages") or not mid:
        return False
    d = s.get("/messages/{id}", _ext(s.pid, mid))
    return bool(d) and _upsert(s.pid, "message.upsert", {**d, "id": _ext(s.pid, mid)})


def ensure_messages_between(s: Session | None, a: str, b: str, since: str) -> bool:
    if not s or not s.has("messages") or not a or not b:
        return False
    n = 0
    for d in Session.items(s.get("/messages", "", {"user_a": _ext(s.pid, a), "user_b": _ext(s.pid, b), "since": since})):
        n += _upsert(s.pid, "message.upsert", d)
    return n > 0


def platform_violations(s: Session | None, uname: str) -> list[dict] | None:
    """平台自己记录的历史处罚（只读参考，不写入本系统违规表）。没配置或失败返回 None。"""
    if not s or not s.has("users") or not uname:
        return None
    data = s.get("/users/{id}/violations", _ext(s.pid, uname))
    if data is None:
        return None
    out = []
    for v in Session.items(data)[:50]:
        out.append({k: str(v.get(k) or "")[:200] for k in ("rule", "penalty", "note", "created_at")})
    return out


def prefetch_report(pid: str, target: dict, reporter: str, transport=None):
    """收到 report.created 时，把被举报对象（及其作者、所在帖子）和举报人先查回来，
    这样规则初筛和建案时就能找到被举报人。失败不影响建案。"""
    from . import community as cm, platforms
    tk, tid = (target or {}).get("kind"), str((target or {}).get("id") or "")
    s = session_for({"platform_id": pid, "no": "report"}, transport)
    if not s or not tid:
        return
    try:
        if tk == "content" and not cm.get_content(platforms.ns(pid, tid)):
            ensure_content(s, platforms.ns(pid, tid))
        elif tk == "message" and not cm.get_message(platforms.ns(pid, tid)):
            ensure_message(s, platforms.ns(pid, tid))
        elif tk == "user" and not cm.get_user(platforms.ns(pid, tid)):
            ensure_user(s, platforms.ns(pid, tid))
        if reporter and not cm.get_user(platforms.ns(pid, reporter)):
            ensure_user(s, platforms.ns(pid, reporter))
    except Exception:  # noqa: BLE001 - 预取只是尽力而为
        pass


# ---------------- V2.2.1 外部规则引擎与判例库 ----------------
def ext_cfg(s: Session | None) -> dict:
    return (s.cfg.get("external") or {"mode": "shadow", "label_map": {}, "certain_threshold": 0.95, "clear_threshold": 0.05}) if s else {}


def external_check(case: dict, transport=None) -> dict | None:
    """初筛后调用平台已有的规则引擎。返回规整后的结论；没配置或失败返回 None（按本系统规则继续）。
    verdict: certain_violation（确定违规，且标签能对上本系统规则）/ certain_normal（确定正常）/ uncertain。"""
    s = session_for(case, transport)
    if not s or not s.has("rules_engine") or case.get("target_kind") not in ("content", "message"):
        return None
    tpl = "/moderation/contents/{id}" if case["target_kind"] == "content" else "/moderation/messages/{id}"
    data = s.get(tpl, _ext(s.pid, case.get("target_id", "")))
    if not isinstance(data, dict):
        return None
    ec = ext_cfg(s)
    labels = []
    for x in (data.get("labels") or [])[:20]:
        if isinstance(x, dict) and isinstance(x.get("label"), str) and isinstance(x.get("score"), (int, float)):
            labels.append({"label": x["label"][:60], "score": max(0.0, min(1.0, float(x["score"])))})
    labels.sort(key=lambda x: -x["score"])
    decision = data.get("decision") if data.get("decision") in ("violation", "normal", "uncertain") else "uncertain"
    top = labels[0] if labels else {"label": "", "score": 0.0}
    rule = ec["label_map"].get(top["label"], "")
    if decision == "violation" and rule and top["score"] >= ec["certain_threshold"]:
        verdict = "certain_violation"
    elif decision == "normal" and top["score"] <= ec["clear_threshold"]:
        verdict = "certain_normal"
    else:
        verdict = "uncertain"
    return {"mode": ec["mode"], "source": s.by_res["rules_engine"]["name"], "decision": decision, "labels": labels[:5],
            "top_label": top["label"], "score": round(top["score"], 4), "rule": rule, "verdict": verdict, "at": db.now()}


def similar_cases(s: Session | None, cid: str, limit: int = 5, kind: str = "content") -> list[dict] | None:
    """平台历史判例库里与被举报内容相似的已判案例（平台提供，只作参考）。没配置或失败返回 None。"""
    if not s or not s.has("similar_cases") or not cid:
        return None
    data = s.get("/similar-cases", "", {("message_id" if kind == "message" else "content_id"): _ext(s.pid, cid), "limit": limit})
    if data is None:
        return None
    out = []
    for x in Session.items(data)[:limit]:
        out.append({"excerpt": str(x.get("excerpt") or "")[:200], "label": str(x.get("label") or "")[:60],
                    "decision": str(x.get("decision") or "")[:20], "decided_at": str(x.get("decided_at") or "")[:19],
                    "score": x.get("score") if isinstance(x.get("score"), (int, float)) else None})
    return out


def agreement(pid: str = "") -> list[dict]:
    """外部规则引擎结论与人工最终结论的一致率（用于判断能否从影子转正）。只统计人工定案的案件。"""
    sql = """SELECT platform_id, status, decided_by, prescreen FROM cases
             WHERE status IN ('executed','dismissed') AND decided_by LIKE 'staff:%'""" + (" AND platform_id=?" if pid else "") + \
          " ORDER BY id DESC LIMIT 5000"
    agg: dict[str, dict] = {}
    for r in db.q(sql, (pid,) if pid else ()):
        try:
            ext = (json.loads(r["prescreen"] or "{}") if isinstance(r["prescreen"], str) else (r["prescreen"] or {})).get("external")
        except ValueError:
            ext = None
        if not ext:
            continue
        a = agg.setdefault(r["platform_id"], {"platform_id": r["platform_id"], "n": 0, "agree": 0,
                                              "certain_violation": 0, "certain_violation_ok": 0, "certain_normal": 0, "certain_normal_ok": 0})
        human_violation = r["status"] == "executed"
        a["n"] += 1
        if ext.get("decision") in ("violation", "normal"):
            a["agree"] += int((ext["decision"] == "violation") == human_violation)
        if ext.get("verdict") == "certain_violation":
            a["certain_violation"] += 1
            a["certain_violation_ok"] += int(human_violation)
        if ext.get("verdict") == "certain_normal":
            a["certain_normal"] += 1
            a["certain_normal_ok"] += int(not human_violation)
    return list(agg.values())
