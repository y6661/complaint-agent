"""V2.1 P3：标准化业务事件接入（业务平台 → 我们）。

POST /v1/events        一次一个事件
GET  /v1/cases/{no}    查询本平台案件的状态与处理建议
GET  /v1/outbox        拉取回推消息（没有配置回调地址的平台用）
POST /v1/outbox/ack    确认已收到

鉴权（所有接口相同）：
  X-CA-Platform:  平台 ID
  X-CA-Timestamp: Unix 秒，和服务器时间相差不能超过 300 秒
  X-CA-Signature: hex(HMAC-SHA256(events 密钥, "<时间戳>.<方法> <路径>\n<原始请求体>"))
  方法和路径参与签名，所以同一个签名不能拿去调用别的接口；GET 的请求体为空字符串，路径含查询串。

幂等：每个事件必须带 event_id（平台自己的唯一编号）。同一平台同一 event_id 重复投递：内容一致 → 返回第一次的结果；
内容不一致 → 409。拒绝的事件（格式错误、签名错误）不占用 event_id。

事件类型：
  user.upsert     {id, nickname?, joined?, level?}
  content.upsert  {id, kind: post|comment, author, content, created_at?, parent?, board?, title?}
  message.upsert  {id, sender, receiver, content, created_at?}
  report.created  {reporter, target: {kind: content|message|user, id}, reason, scenario?, attachments?}
                  → 建案并进入自动核查；处罚永远需要人工确认（自动处罚开关不受影响）
  appeal.created  {case_no, appellant, reason}
  risk.anomaly    {metric, baseline, current, before, after} → 方案 B 或人工复核
  risk.report_review {case_no, claim_summary?} → 方案 B 模型调查或人工复核

所有编号都是平台内的编号，我们存储时自动加「平台:」前缀，任何查询都只会落在本平台。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import community as cm
from . import db, outbox, plan_ab, platforms, rules

router = APIRouter(prefix="/v1")

SCHEMA = """
CREATE TABLE IF NOT EXISTS platform_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, platform_id TEXT NOT NULL, event_id TEXT NOT NULL, type TEXT, body_sha256 TEXT,
  result TEXT, received_at TEXT, UNIQUE(platform_id, event_id)
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

MAX_BODY = 256 * 1024
SKEW = 300
RATE_PER_MIN = 600
TYPES = ("user.upsert", "content.upsert", "message.upsert", "report.created", "appeal.created")
_rate: dict = {}
_rate_lock = threading.Lock()
_event_lock = threading.Lock()


def canonical(ts: str, method: str, path: str, body: bytes) -> bytes:
    return f"{ts}.{method.upper()} {path}\n".encode() + body


def sign(secret: str, ts: str, method: str, path: str, body: bytes) -> str:
    """业务平台签名的参考实现（SDK / 测试 / 演示用）。"""
    return hmac.new(secret.encode(), canonical(ts, method, path, body), hashlib.sha256).hexdigest()


async def _auth(request: Request) -> tuple[str, bytes]:
    pid = request.headers.get("x-ca-platform", "")
    ts = request.headers.get("x-ca-timestamp", "")
    sig = request.headers.get("x-ca-signature", "")
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "请求体过大")
    p = platforms.get(pid) if platforms.ID_RE.match(pid or "") else None
    if not p or pid == platforms.DEFAULT or p["status"] != "active":
        raise HTTPException(401, "签名无效")
    if not ts.isdigit() or abs(int(ts) - int(time.time())) > SKEW:
        raise HTTPException(401, "签名无效或时间戳过期")
    path = request.url.path + (("?" + request.url.query) if request.url.query else "")
    good = sign(platforms.secret(pid, "events"), ts, request.method, path, body)
    if not hmac.compare_digest(good, sig or ""):
        raise HTTPException(401, "签名无效")
    now = int(time.time()) // 60
    with _rate_lock:
        k = (pid, now)
        _rate[k] = _rate.get(k, 0) + 1
        for old in [x for x in _rate if x[1] < now - 1]:
            _rate.pop(old, None)
        if _rate[k] > RATE_PER_MIN:
            raise HTTPException(429, "请求太频繁")
    return pid, body


def _s(d: dict, k: str, n: int, required: bool = True) -> str:
    v = d.get(k, "")
    if v is None:
        v = ""
    if not isinstance(v, (str, int)):
        raise ValueError(f"{k} 须为字符串")
    v = str(v).strip()
    if required and not v:
        raise ValueError(f"缺少 {k}")
    if len(v) > n:
        raise ValueError(f"{k} 过长")
    return v


def _ext_id(d: dict, k: str) -> str:
    v = _s(d, k, 128)
    if not platforms.SUB_RE.match(v):
        raise ValueError(f"{k} 只能包含字母、数字和 _ . @ -")
    return v


def _time(d: dict, k: str = "created_at") -> str:
    v = _s(d, k, 19, required=False)
    if v and not __import__("re").fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", v):
        raise ValueError(f"{k} 格式须为 YYYY-MM-DD HH:MM:SS")
    return v or db.now()


def _handle(pid: str, typ: str, d: dict) -> dict:
    if typ == "user.upsert":
        un = cm.upsert_user(pid, _ext_id(d, "id"), _s(d, "nickname", 60, False), _time(d, "joined"), int(d.get("level") or 0))
        return {"user": platforms.strip_ns(pid, un)}
    if typ == "content.upsert":
        kind = _s(d, "kind", 10)
        if kind not in ("post", "comment"):
            raise ValueError("kind 只能是 post / comment")
        parent = _ext_id(d, "parent") if d.get("parent") else ""
        if kind == "comment" and not parent:
            raise ValueError("评论须给出 parent")
        cid = cm.upsert_content(pid, _ext_id(d, "id"), kind, _ext_id(d, "author"), _s(d, "content", 20000), _time(d),
                                parent, _s(d, "board", 60, False), _s(d, "title", 200, False))
        return {"content": platforms.strip_ns(pid, cid)}
    if typ == "message.upsert":
        mid = cm.upsert_message(pid, _ext_id(d, "id"), _ext_id(d, "sender"), _ext_id(d, "receiver"), _s(d, "content", 20000), _time(d))
        return {"message": platforms.strip_ns(pid, mid)}
    if typ == "report.created":
        reporter = _ext_id(d, "reporter")
        t = d.get("target") if isinstance(d.get("target"), dict) else {}
        tk = _s(t, "kind", 10)
        if tk not in ("content", "message", "user"):
            raise ValueError("target.kind 只能是 content / message / user")
        tid = _ext_id(t, "id")
        atts = d.get("attachments") or []
        if not isinstance(atts, list) or len(atts) > 10 or not all(isinstance(a, str) and len(a) <= 500 for a in atts):
            raise ValueError("attachments 须为最多 10 条的字符串列表")
        rep = platforms.ns(pid, reporter)
        if not cm.get_user(rep):
            cm.upsert_user(pid, reporter)
        case = rules.create_case(rep, None, tid, _s(d, "reason", 2000, False), None, _s(d, "scenario", 30, False), atts,
                                 platform=pid, target_kind=tk, external_id=str(d.get("_event_id", ""))[:128])
        rules.audit(case["id"], f"platform:{pid}", "平台事件建案", {"target_kind": tk})
        rules.process_async(case["id"])
        return {"case_no": case["no"], "status": "received", "found_target": bool(case["accused"])}
    if typ == "appeal.created":
        orig = rules.case_by_no(_s(d, "case_no", 40))
        appellant = platforms.ns(pid, _ext_id(d, "appellant"))
        if not orig or orig.get("platform_id") != pid or orig["accused"] != appellant or orig["status"] != "executed":
            raise LookupError("找不到可以申诉的处罚（只能申诉本平台、本人、已执行且未在申诉中的处罚）")
        ap = rules.create_appeal(orig, None, _s(d, "reason", 2000), None)
        return {"appeal_no": ap["no"], "status": "pending_review"}
    raise ValueError("不支持的事件类型")


@router.post("/events")
async def post_event(request: Request):
    pid, body = await _auth(request)
    try:
        ev = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(400, "请求体不是 JSON")
    if isinstance(ev, dict) and ev.get("type") in plan_ab.EVENT_TYPES:
        return await run_in_threadpool(process, pid, ev)
    return process(pid, ev)


def process(pid: str, ev) -> dict:
    """处理一个事件（推送接口和只读拉取适配器共用同一套校验、幂等和隔离逻辑）。错误抛 HTTPException。"""
    if not isinstance(ev, dict):
        raise HTTPException(400, "请求体须为对象")
    eid, typ, data = ev.get("event_id"), ev.get("type"), ev.get("data")
    if not isinstance(eid, str) or not platforms.SUB_RE.match(eid):
        raise HTTPException(400, "event_id 必填：字母、数字和 _ . @ -，最长 128")
    if typ not in (*TYPES, *plan_ab.EVENT_TYPES):
        raise HTTPException(400, "type 只能是：" + " / ".join((*TYPES, *plan_ab.EVENT_TYPES)))
    if not isinstance(data, dict):
        raise HTTPException(400, "data 须为对象")
    digest = hashlib.sha256(json.dumps({"type": typ, "data": data}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if typ not in plan_ab.EVENT_TYPES:
        return _save_event(pid, eid, typ, data, digest)
    lock = plan_ab.entry_lock(pid, eid)
    if not lock.acquire(blocking=False):
        raise HTTPException(503, "Investigation already in progress; retry", headers={"Retry-After": "2"})
    try:
        old = _cached_result(pid, eid, digest)
        if old is not None:
            return old
        try:
            prepared = plan_ab.prepare(pid, eid, data, typ)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _save_event(pid, eid, typ, data, digest, prepared)
    finally:
        lock.release()


def _save_event(pid, eid, typ, data, digest, prepared=None):
    with _event_lock, db.transaction():
        old = _cached_result(pid, eid, digest)
        if old is not None:
            return old
        try:
            if prepared is None:
                res = {**_handle(pid, typ, {**data, "_event_id": eid}), "plan": "A"}
            else:
                res = plan_ab.record(pid, eid, data, prepared)
            db.x("INSERT INTO platform_events(platform_id,event_id,type,body_sha256,result,received_at) VALUES(?,?,?,?,?,?)",
                 (pid, eid, typ, digest, json.dumps({"ok": True, **res}, ensure_ascii=False), db.now()))
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    return {"ok": True, **res, "idempotent": False}


def _cached_result(pid, eid, digest):
    old = db.one("SELECT body_sha256, result FROM platform_events WHERE platform_id=? AND event_id=?", (pid, eid))
    if old is None:
        return None
    if old["body_sha256"] != digest:
        raise HTTPException(409, "同一个 event_id 已经用于另一个内容不同的事件")
    result = json.loads(old["result"])
    if "plan" not in result:
        result["plan"] = "A"
    return {**result, "idempotent": True}


@router.get("/cases/{no}")
async def get_case(no: str, request: Request):
    pid, _ = await _auth(request)
    c = rules.case_by_no(no)
    if not c or c.get("platform_id") != pid:  # 其他平台的案件一律当作不存在
        raise HTTPException(404, "案件不存在")
    cfg = rules.load_cfg()
    return {"case_no": c["no"], "kind": c["kind"], "external_id": c.get("external_id", ""),
            "status": c["status"], "status_cn": rules.STATUS_CN.get(c["status"], c["status"]),
            "target": {"kind": c["target_kind"], "id": platforms.strip_ns(pid, c["target_id"] or "")},
            "recommendation": ({"rule": c["final_rule"], "rule_name": cfg["rules"].get(c["final_rule"], {}).get("name", ""),
                                "penalty": c["final_penalty"], "penalty_name": cfg["penalties"].get(c["final_penalty"], {}).get("name", "")}
                               if c["status"] in ("executed", "appealed", "upheld") else None),
            "decided_by_human": (c.get("decided_by") or "").startswith("staff:"), "external_write": False,
            "updated_at": c["updated_at"]}


@router.get("/outbox")
async def pull_outbox(request: Request, limit: int = 50):
    pid, _ = await _auth(request)
    return {"items": outbox.pull(pid, limit)}


@router.post("/outbox/ack")
async def ack_outbox(request: Request):
    pid, body = await _auth(request)
    try:
        ids = json.loads(body or b"{}").get("ids") or []
        ids = [int(i) for i in ids]
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "ids 须为整数列表")
    return {"acked": outbox.ack(pid, ids)}
