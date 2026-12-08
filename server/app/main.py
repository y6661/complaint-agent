"""HTTP 接口：小程序用户端 /api/*，管理后台 /admin/*。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from . import config

config.validate_http_config()

from . import agent, community, db, image_ocr, rbac, reviewops, rules, ruleset, staff_access, staff_sso  # noqa: E402
from .kb import INDEX  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")

staff_access.staff_table()
app = FastAPI(title="论坛投诉客服 Agent")
if config.CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS,
                       allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])

# 用户 token 的签名密钥：存在 data/ 下，首次启动自动生成
from . import platforms  # noqa: E402

SECRET = platforms.server_secret()


def sign(uid: str) -> str:
    payload = f"{uid}|{int(time.time()) + 86400}"
    mac = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{mac}".encode()).decode()


def current_user(authorization: str = Header("")) -> str:
    try:
        if not authorization.startswith("Bearer ") or len(authorization) > 2048:
            raise ValueError
        raw = base64.urlsafe_b64decode(authorization[7:].strip()).decode()
        payload, mac = raw.rsplit("|", 1)
        uid, expiry = payload.rsplit("|", 1)
        if int(expiry) <= int(time.time()) or (uid.startswith("dev_") and not config.DEV_LOGIN):
            raise ValueError
    except (ValueError, UnicodeError):
        raise HTTPException(401, "登录已失效")
    if not hmac.compare_digest(mac.encode(), hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest().encode()):
        raise HTTPException(401, "登录已失效")
    if uid.startswith("p:"):  # V2.1：平台被停用后，该平台用户的会话立即失效
        p = platforms.get(platforms.platform_of_uid(uid))
        if not p or p["status"] != "active":
            raise HTTPException(401, "登录已失效")
    return uid


def admin_only(request: Request, x_admin_token: str = Header("")) -> dict:
    """识别员工会话；角色与对象授权由调用方明确声明。"""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        staff_access.same_origin(request)
    st = staff_access.session_staff(request.cookies.get(staff_access.COOKIE, ""), SECRET)
    if not st and config.APP_ENV == "development":
        st = staff_access.staff_by_password(x_admin_token)
    if st:
        staff = {"name": st["name"], "role": st["role"]}
        route = request.scope.get("route")
        staff_access.platform_gate(staff, getattr(route, "path", request.url.path))
        return staff
    raise HTTPException(401, "后台会话已失效")


class StaffLogin(BaseModel):
    password: str


def _staff_cookie(response, token):
    response.set_cookie(staff_access.COOKIE, token, max_age=staff_access.STAFF_TTL, httponly=True,
                        secure=config.strict(), samesite="strict", path="/admin")
    response.headers["Cache-Control"] = "no-store"


@app.get("/admin/sso/status")
def staff_sso_status():
    return {"enabled": staff_sso.settings() is not None}


@app.get("/admin/sso/start")
def staff_sso_start(request: Request):
    return staff_sso.start(request)


@app.get("/admin/sso/callback")
def staff_sso_callback(request: Request, code: str = "", state: str = ""):
    staff, peer, identity = staff_sso.complete(request, code, state)
    token = staff_access.open_session(staff, peer, SECRET, request.cookies.get(staff_access.COOKIE, ""), identity)
    response = RedirectResponse("/admin", 303)
    _staff_cookie(response, token)
    response.headers["Referrer-Policy"] = "no-referrer"
    response.delete_cookie(staff_sso.COOKIE, path=staff_sso.CALLBACK, secure=config.strict(),
                           httponly=True, samesite="lax")
    rules.audit(0, actor(staff), "企业单点登录", {})
    return response


@app.post("/admin/api/login")
def staff_login(body: StaffLogin, request: Request, response: Response):
    staff_access.same_origin(request)
    peer = staff_access.login_attempt(request)
    staff = staff_access.staff_by_password(body.password)
    if not staff:
        raise HTTPException(401, "管理口令不对")
    token = staff_access.open_session(staff, peer, SECRET, request.cookies.get(staff_access.COOKIE, ""))
    _staff_cookie(response, token)
    rules.audit(0, actor(staff), "后台登录", {})
    return {"ok": True}


@app.post("/admin/api/logout")
def staff_logout(request: Request, response: Response):
    staff_access.same_origin(request)
    staff_access.close_session(request.cookies.get(staff_access.COOKIE, ""))
    response.delete_cookie(staff_access.COOKIE, path="/admin", secure=config.strict(),
                           httponly=True, samesite="strict")
    return {"ok": True}


def perm(p: str):
    """按权限点授权（V0.9）。"""
    def dep(staff: dict = Depends(admin_only)) -> dict:
        if not rbac.can(staff["role"], p) and not staff_access.has_grant(staff["name"], p):
            raise HTTPException(403, f"当前角色（{rbac.ROLE_CN.get(staff['role'], staff['role'])}）没有权限：{p}")
        why = staff_access.scope_denies(staff, p)
        if why:
            raise HTTPException(403, why)
        return staff
    return dep


def require_admin(staff: dict = Depends(admin_only)) -> dict:
    if staff["role"] != "admin":
        raise HTTPException(403, "需要 admin 角色")
    return staff


def actor(staff: dict) -> str:
    return f"staff:{staff['name']}"


@app.get("/admin/api/me")
def me(staff: dict = Depends(admin_only)):
    return {**staff, "role_cn": rbac.ROLE_CN.get(staff["role"], staff["role"]),
            "perms": sorted(p for p in rbac.PERMS if rbac.can(staff["role"], p) or staff_access.has_grant(staff["name"], p)),
            "ticket_meta": {"categories": agent.CATEGORIES, "status": agent.STATUS_CN}}


# ================= 小程序用户端 =================
class LoginIn(BaseModel):
    code: str = ""
    device_id: str = ""
    platform_token: str = ""


@app.get("/api/login/methods")
def login_methods():
    return {"methods": platforms.login_methods()}


@app.post("/api/login")
async def login(body: LoginIn):
    if body.platform_token:  # V2.1：业务平台签发的用户令牌（任何业务系统都能接入，不依赖微信）
        try:
            pid, sub = platforms.verify_user_token(body.platform_token)
        except (ValueError, TypeError, UnicodeError):
            raise HTTPException(401, "平台令牌无效或已过期")
        uid = platforms.uid_for(pid, sub)
        db.ensure_user(uid)
        db.x("UPDATE users SET forum_uid=?, platform_id=? WHERE id=?", (platforms.ns(pid, sub), pid, uid))  # 身份由平台担保，无需再绑定
        p = platforms.get(pid)
        return {"token": sign(uid), "dev_mode": False, "platform": pid, "community": p["name"]}
    if not config.DEV_LOGIN:
        if not (config.WX_APPID and config.WX_SECRET):
            raise HTTPException(400, "没有启用微信登录，请用业务平台签发的令牌（platform_token）登录")
        if not body.code:
            raise HTTPException(400, "需要微信登录凭证")
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get("https://api.weixin.qq.com/sns/jscode2session", params={
                    "appid": config.WX_APPID, "secret": config.WX_SECRET,
                    "js_code": body.code, "grant_type": "authorization_code"})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "微信登录服务暂不可用")
        if not isinstance(data, dict) or not isinstance(data.get("openid"), str) or not data["openid"]:
            raise HTTPException(400, "微信登录失败")
        uid = "wx_" + data["openid"]
    else:  # 开发模式：没有配置 AppSecret，用小程序生成的设备 ID 当用户
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", body.device_id or ""):
            raise HTTPException(400, "device_id 不合法")
        uid = "dev_" + body.device_id
    db.ensure_user(uid)
    return {"token": sign(uid), "dev_mode": config.DEV_LOGIN,
            "community": config.COMMUNITY_NAME}


def _public_msgs(sid: int, after: int) -> list[dict]:
    out = []
    for m in db.messages(sid, after):
        out.append({"id": m["id"], "role": m["role"], "content": m["content"], "time": m["created_at"],
                    "ticket": m["meta"].get("ticket"), "category": agent.CATEGORIES.get(
                        (m["meta"].get("cls") or {}).get("category", ""), "")})
    return out


@app.get("/api/messages")
def get_messages(after: int = 0, uid: str = Depends(current_user)):
    s = db.current_session(uid)
    return {"session": s["id"], "mode": s["mode"], "messages": _public_msgs(s["id"], after)}


class ChatIn(BaseModel):
    text: str
    after: int = 0


@app.post("/api/chat")
async def chat(body: ChatIn, uid: str = Depends(current_user)):
    if not body.text.strip():
        raise HTTPException(400, "内容为空")
    res = await run_in_threadpool(agent.handle, uid, body.text)
    return {**res, "messages": _public_msgs(res["session"], body.after)}


@app.post("/api/human")
async def to_human(after: int = 0, uid: str = Depends(current_user)):
    res = await run_in_threadpool(agent.force_handoff, uid)
    return {**res, "messages": _public_msgs(res["session"], after)}


@app.post("/api/session/new")
def new_session(uid: str = Depends(current_user)):
    s = db.current_session(uid)
    db.update_session(s["id"], mode="closed")
    s = db.current_session(uid)
    return {"session": s["id"], "mode": s["mode"], "messages": []}


def _ticket_public(t: dict) -> dict:
    return {"no": t["no"], "title": t["title"], "category": agent.CATEGORIES.get(t["category"], t["category"]),
            "status": t["status"], "status_text": agent.STATUS_CN.get(t["status"], t["status"]),
            "priority": agent.PRIORITY_CN.get(t["priority"], t["priority"]), "detail": t["detail"],
            "target": t["target"], "resolution": t["resolution"],
            "created_at": t["created_at"], "updated_at": t["updated_at"]}


@app.get("/api/tickets")
def my_tickets(uid: str = Depends(current_user)):
    rows = db.q("SELECT * FROM tickets WHERE user_id=? ORDER BY id DESC", (uid,))
    return [_ticket_public(t) for t in rows]


def _my_ticket(no: str, uid: str) -> dict:
    t = db.ticket_by_no(no)
    if not t or t["user_id"] != uid:
        raise HTTPException(404, "工单不存在")
    return t


@app.get("/api/tickets/{no}")
def my_ticket(no: str, uid: str = Depends(current_user)):
    t = _my_ticket(no, uid)
    logs = [{"time": l["created_at"], "actor": {"user": "我", "ai": "AI客服", "staff": "客服"}.get(l["actor"], l["actor"]),
             "action": l["action"], "note": l["note"]} for l in db.ticket_logs(t["id"])]
    return {**_ticket_public(t), "logs": logs}


class NoteIn(BaseModel):
    text: str


@app.post("/api/tickets/{no}/supplement")
def supplement(no: str, body: NoteIn, uid: str = Depends(current_user)):
    t = _my_ticket(no, uid)
    if t["status"] in ("closed",):
        raise HTTPException(400, "工单已关闭")
    db.log_ticket(t["id"], "user", "补充说明", body.text.strip()[:1000])
    if t["status"] in ("resolved", "rejected"):
        db.update_ticket(t["id"], "user", "用户补充后重新打开", status="open")
    return {"ok": True}


# ================= 管理后台 =================
@app.get("/admin")
def admin_page():
    from . import setup_wizard
    if setup_wizard.active():  # V2.1 P6：还没有任何后台口令 → 先完成首次配置
        from fastapi.responses import HTMLResponse
        return HTMLResponse("<p>还没有完成首次配置。请在服务器本机浏览器打开 <a href='/setup'>/setup</a>。</p>")
    return FileResponse(config.ADMIN_DIR / "index.html")


@app.get("/admin/api/stats", dependencies=[Depends(perm("view"))])
def stats():
    by_status = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM tickets GROUP BY status")}
    by_cat = [{"category": agent.CATEGORIES.get(r["category"], r["category"]), "n": r["n"]}
              for r in db.q("SELECT category, COUNT(*) n FROM tickets GROUP BY category ORDER BY n DESC")]
    waiting = db.one("SELECT COUNT(*) n FROM sessions WHERE mode='human'")["n"]
    total_sessions = db.one("SELECT COUNT(*) n FROM sessions")["n"]
    handed = db.one("SELECT COUNT(*) n FROM sessions WHERE handoff_reason!=''")["n"]
    cases = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM cases GROUP BY status")}
    decided = {r["decided_by"]: r["n"] for r in db.q("SELECT decided_by, COUNT(*) n FROM cases WHERE decided_by!='' GROUP BY decided_by")}
    return {"tickets": by_status, "categories": by_cat, "waiting_human": waiting, "cases": cases, "decided_by": decided,
            "pending_review": cases.get("pending_review", 0),
            "sessions": total_sessions, "ai_resolve_rate": round(1 - handed / total_sessions, 3) if total_sessions else None}


@app.get("/admin/api/sessions")
def sessions(mode: str = "", platform: str = "", staff: dict = Depends(perm("support.read"))):
    sql = """SELECT s.*, u.forum_uid,
             (SELECT content FROM messages WHERE session_id=s.id AND role='user' ORDER BY id DESC LIMIT 1) last_user_msg,
             (SELECT COUNT(*) FROM messages WHERE session_id=s.id) n_msgs
             FROM sessions s LEFT JOIN users u ON u.id=s.user_id"""
    scope, args = staff_access.assigned_filter(staff, "session", "s.id")
    sql += " WHERE " + scope
    if mode:
        sql += " AND s.mode=?"
        args += (mode,)
    if platform:
        sql += " AND u.platform_id=?"
        args += (platform,)
    return db.q(sql + " ORDER BY s.updated_at DESC LIMIT 100", args)


@app.get("/admin/api/sessions/{sid}")
def session_detail(sid: int, staff: dict = Depends(perm("support.read"))):
    staff_access.check_object(staff, "session", sid)
    rules.audit(0, actor(staff), "读取会话", {"id": sid})
    s = db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    if not s:
        raise HTTPException(404)
    tickets = db.q("SELECT no, title, status, priority FROM tickets WHERE session_id=?", (sid,))
    return {"session": s, "messages": db.messages(sid), "tickets": tickets}


@app.post("/admin/api/sessions/{sid}/reply")
def staff_reply(sid: int, body: NoteIn, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "session", sid)
    if not db.one("SELECT id FROM sessions WHERE id=?", (sid,)):
        raise HTTPException(404)
    db.add_message(sid, "staff", body.text.strip())
    db.update_session(sid, mode="human")
    return {"ok": True}


@app.post("/admin/api/sessions/{sid}/release")
def release(sid: int, staff: dict = Depends(perm("case.review"))):
    """人工处理完，把会话交还给 AI。"""
    staff_access.check_object(staff, "session", sid)
    if not db.one("SELECT id FROM sessions WHERE id=?", (sid,)):
        raise HTTPException(404)
    db.update_session(sid, mode="ai", unresolved=0)
    db.add_message(sid, "system", "人工客服已结束接待，后续由 AI 客服继续为你服务")
    return {"ok": True}


@app.get("/admin/api/tickets")
def tickets(status: str = "", category: str = "", platform: str = "", staff: dict = Depends(perm("support.read"))):
    scope, params = staff_access.assigned_filter(staff, "ticket", "t.id")
    sql = "SELECT t.*, u.forum_uid FROM tickets t LEFT JOIN users u ON u.id=t.user_id WHERE " + scope
    args = list(params)
    if status:
        sql += " AND t.status=?"
        args.append(status)
    if category:
        sql += " AND t.category=?"
        args.append(category)
    if platform:
        sql += " AND u.platform_id=?"
        args.append(platform)
    sql += """ ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END,
               t.id DESC LIMIT 200"""
    return {"tickets": db.q(sql, tuple(args)), "categories": agent.CATEGORIES, "status": agent.STATUS_CN}


@app.get("/admin/api/tickets/{tid}")
def ticket_detail(tid: int, staff: dict = Depends(perm("support.read"))):
    staff_access.check_object(staff, "ticket", tid)
    rules.audit(0, actor(staff), "读取工单", {"id": tid})
    t = db.get_ticket(tid)
    if not t:
        raise HTTPException(404)
    return {"ticket": t, "logs": db.ticket_logs(tid)}


class TicketUpdate(BaseModel):
    status: str | None = None
    priority: str | None = None
    resolution: str | None = None
    note: str = ""


@app.post("/admin/api/tickets/{tid}")
def update_ticket(tid: int, body: TicketUpdate, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "ticket", tid)
    t = db.get_ticket(tid)
    if not t:
        raise HTTPException(404)
    fields = {k: v for k, v in body.model_dump().items() if k != "note" and v is not None}
    if body.status and body.status not in agent.STATUS_CN:
        raise HTTPException(400, "状态不对")
    if fields or body.note:
        db.update_ticket(tid, actor(staff), body.note, **fields)
    # 状态有变化时通知用户（写进他当前会话）
    if body.status and body.status != t["status"]:
        s = db.current_session(t["user_id"])
        msg = f"你的工单 {t['no']}「{t['title']}」状态更新为：{agent.STATUS_CN[body.status]}"
        if body.resolution:
            msg += f"\n处理结果：{body.resolution}"
        db.add_message(s["id"], "system", msg, {"ticket": t["no"]})
    return {"ok": True}


class CorrectionIn(BaseModel):
    question: str
    answer: str
    message_id: int | None = None


@app.get("/admin/api/corrections", dependencies=[Depends(require_admin)])
def corrections():
    return db.q("SELECT * FROM corrections ORDER BY id DESC")


@app.post("/admin/api/corrections", dependencies=[Depends(perm("case.review"))])
def add_correction(body: CorrectionIn):
    wrong = ""
    if body.message_id:
        m = db.one("SELECT content FROM messages WHERE id=?", (body.message_id,))
        wrong = m["content"] if m else ""
    # V2.1：纠错答案属于提问用户所在的平台，只在该平台的客服检索里出现
    pr = db.one("""SELECT u.platform_id p FROM messages m JOIN sessions s ON s.id=m.session_id JOIN users u ON u.id=s.user_id
                   WHERE m.id=?""", (body.message_id,)) if body.message_id else None
    cid = db.x("INSERT INTO corrections(question, wrong_answer, answer, message_id, created_at, platform_id) VALUES(?,?,?,?,?,?)",
               (body.question.strip(), wrong, body.answer.strip(), body.message_id, db.now(), (pr or {}).get("p") or "default"))
    INDEX.reload()
    return {"ok": True, "id": cid}


@app.delete("/admin/api/corrections/{cid}", dependencies=[Depends(require_admin)])
def del_correction(cid: int):
    db.x("UPDATE corrections SET enabled=0 WHERE id=?", (cid,))
    INDEX.reload()
    return {"ok": True}


def _kb_file(name: str):
    if not re.fullmatch(r"[\w\-一-鿿]+\.md", name):
        raise HTTPException(400, "文件名只能是 xxx.md")
    return config.KNOWLEDGE_DIR / name


@app.get("/admin/api/knowledge", dependencies=[Depends(perm("policy.read"))])
def kb_list():
    return [{"name": f.name, "size": f.stat().st_size} for f in sorted(config.KNOWLEDGE_DIR.glob("*.md"))]


@app.get("/admin/api/knowledge/{name}", dependencies=[Depends(perm("policy.read"))])
def kb_get(name: str):
    f = _kb_file(name)
    if not f.exists():
        raise HTTPException(404)
    return {"name": name, "content": f.read_text(encoding="utf-8")}


class KBIn(BaseModel):
    content: str


@app.put("/admin/api/knowledge/{name}", dependencies=[Depends(require_admin)])
def kb_put(name: str, body: KBIn):
    _kb_file(name).write_text(body.content, encoding="utf-8")
    INDEX.reload()
    return {"ok": True, "chunks": len(INDEX.chunks)}


@app.get("/admin/api/search")
def kb_search(q: str, staff: dict = Depends(perm("policy.read"))):
    hits = INDEX.search(q, 5, include_corrections=staff["role"] == "admin", platform=None if staff["role"] == "admin" else "default")
    return [{"score": round(s, 2), "title": c.title, "source": c.source, "text": c.text} for s, c in hits]


# ---------- 举报案件 ----------
@app.get("/admin/api/cases")
def cases(status: str = "", kind: str = "", platform: str = "", staff: dict = Depends(perm("case.read"))):
    sql, args = "SELECT id,no,kind,reporter,accused,target_id,scenario,status,final_rule,final_penalty,route_reason,decided_by,created_at,updated_at,platform_id FROM cases WHERE 1=1", []
    if platform:
        sql += " AND platform_id=?"
        args.append(platform)
    scope, params = staff_access.assigned_filter(staff, "case", "id")
    sql += " AND " + scope
    args.extend(params)
    if status:
        sql += " AND status=?"
        args.append(status)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    cfg = rules.load_cfg()
    return {"cases": db.q(sql + " ORDER BY id DESC LIMIT 300", tuple(args)), "status": rules.STATUS_CN,
            "rules": {k: v["name"] for k, v in cfg["rules"].items()},
            "penalties": {k: v["name"] for k, v in cfg["penalties"].items()}, "mode": cfg["mode"]}


@app.post("/admin/api/cases/{cid}/ocr")
async def case_ocr(cid: int, request: Request, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    if not rules.get_case(cid):
        raise HTTPException(404)
    if not image_ocr.settings():
        raise HTTPException(404, "图片识别未配置")
    mime = request.headers.get("content-type", "").lower().split(";", 1)[0]
    if mime not in image_ocr.FORMATS:
        raise HTTPException(415, "只支持 PNG 或 JPEG")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > image_ocr.MAX_BYTES:
            raise HTTPException(413, "图片大小需在 5 MB 以内")
        raw.extend(chunk)
    result = await run_in_threadpool(image_ocr.recognize, raw, mime)
    rules.audit(cid, actor(staff), "本地图片识别", {"status": result["status"]})
    return result


@app.get("/admin/api/cases/{cid}")
def case_detail(cid: int, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    rules.audit(cid, actor(staff), "读取案件", {})
    c = rules.get_case(cid)
    if not c:
        raise HTTPException(404)
    from .investigator import Scope
    scope = Scope(c, rules.load_cfg())
    ev_ids = {community._norm_id(e.get("id", "")) for e in c["verdict"].get("evidence", [])}
    if c["target_kind"] in ("content", "message"):
        ev_ids.add(c["target_id"])
    platform = {}
    for i in sorted(x for x in ev_ids if x):
        if i.startswith("M"):
            message = community.get_message(i)
            if scope.message_ok(message):
                platform[i] = message
        else:
            content = community.get_content(i)
            if scope.content_ok(content):
                platform[i] = {**content, "edits": community.edit_history(i)}
    extra = {}
    if c["kind"] == "appeal" and c["parent_case"]:
        original = rules.get_case(c["parent_case"])
        if original:
            extra["original"] = {k: original[k] for k in ("id", "no", "status", "final_rule", "final_penalty")}
    merged = db.q("SELECT no, reporter, reason FROM cases WHERE parent_case=? AND status='merged'", (cid,))
    audit_rows = db.q("SELECT * FROM audit WHERE case_id=? ORDER BY id", (cid,))
    return {"ocr_available": image_ocr.settings() is not None, "case": c, "audit": audit_rows, "platform": platform, "merged": merged,
            "reporter": community.get_user(c["reporter"]) if c["reporter"] else None,
            "accused": community.get_user(c["accused"]) if c["accused"] else None,
            "accused_violations": community.violations(c["accused"], include_revoked=True) if c["accused"] else [], **extra}


class Assignment(BaseModel):
    name: str


@app.put("/admin/api/assignments/{kind}/{object_id}")
def assign_object(kind: str, object_id: int, body: Assignment, staff: dict = Depends(require_admin)):
    table = {"case": "cases", "session": "sessions", "ticket": "tickets"}.get(kind)
    assignee = staff_access.staff_table().get(body.name)
    if not table or not db.one(f"SELECT id FROM {table} WHERE id=?", (object_id,)):
        raise HTTPException(404)
    if not assignee or assignee["role"] != "reviewer":
        raise HTTPException(400, "请选择有效的审核员")
    db.x("""INSERT INTO staff_assignments(kind,object_id,name) VALUES(?,?,?)
            ON CONFLICT(kind,object_id) DO UPDATE SET name=excluded.name""",
         (kind, object_id, body.name))
    rules.audit(object_id if kind == "case" else 0, actor(staff), "分配审核", {"kind": kind, "id": object_id, "name": body.name})
    return {"ok": True}


class Decision(BaseModel):
    rule: str = ""
    penalty: str = ""
    reason: str = ""
    malicious: bool = False
    accept: bool = False
    outcome: str = ""   # V2 No.013 申诉：uphold / partial / revoke / need_evidence


def _case_or_404(cid):
    c = rules.get_case(cid)
    if not c:
        raise HTTPException(404)
    return c


@app.post("/admin/api/cases/{cid}/approve")
def case_approve(cid: int, body: Decision, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "case", cid)
    c = _case_or_404(cid)
    if c["kind"] != "report":
        raise HTTPException(400, "只有举报可以执行处罚")
    if c["status"] != "pending_review":
        raise HTTPException(409, "案件已被处理或不在待审核状态，请刷新")
    cfg = rules.load_cfg()
    rule, pen = body.rule or c["final_rule"], body.penalty or c["final_penalty"]
    if rule not in cfg["rules"] or pen not in cfg["penalties"]:
        raise HTTPException(400, "请选择规则和处罚")
    if pen in cfg.get("heavy_penalties", []) and staff["role"] != "admin":
        raise HTTPException(403, f"重处罚（{cfg['penalties'][pen]['name']}）需要 admin 角色确认")
    who = actor(staff)
    try:  # V2 No.013：分级复核（默认策略下直接是最终意见，行为不变）
        reviewops.vote(c, who, staff["role"], "approve", rule, pen, body.reason)
    except reviewops.NeedsMore as e:
        return {"ok": True, "pending": e.info}
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if (rule, pen) != (c["final_rule"], c["final_penalty"]):
        rules.audit(cid, who, "人工改判", {"from": [c["final_rule"], c["final_penalty"]], "to": [rule, pen], "reason": body.reason})
    try:
        done = rules.execute(cid, rule, pen, who, body.reason or "人工确认", from_status=("pending_review", "needs_evidence"))
    except rules.ExecutionBlocked as e:
        raise HTTPException(409, f"执行前安全检查未通过：{e}")
    if not done:
        raise HTTPException(409, "案件已被处理，请刷新")
    return {"ok": True}


@app.post("/admin/api/cases/{cid}/dismiss")
def case_dismiss(cid: int, body: Decision, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "case", cid)
    c = _case_or_404(cid)
    if c["kind"] != "report":
        raise HTTPException(400, "只有举报可以驳回")
    if c["status"] not in ("pending_review", "needs_evidence"):
        raise HTTPException(409, "案件不在待审核状态，请刷新")
    try:  # V2 No.013：分级复核
        reviewops.vote(c, actor(staff), staff["role"], "dismiss", "", "", body.reason)
    except reviewops.NeedsMore as e:
        return {"ok": True, "pending": e.info}
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not rules.dismiss(cid, actor(staff), body.reason or "经人工复核未发现违规", body.malicious, from_status=("pending_review", "needs_evidence")):
        raise HTTPException(409, "案件不在待审核状态，请刷新")
    return {"ok": True}


@app.post("/admin/api/cases/{cid}/revoke")
def case_revoke(cid: int, body: Decision, staff: dict = Depends(require_admin)):
    _case_or_404(cid)
    try:
        rules.revoke(cid, actor(staff), body.reason or "人工撤回")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/admin/api/cases/{cid}/appeal")
def case_appeal(cid: int, body: Decision, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "case", cid)
    c = _case_or_404(cid)
    if c["kind"] != "appeal":
        raise HTTPException(400, "不是申诉")
    outcome = body.outcome or ("revoke" if body.accept else "uphold")
    if outcome in ("revoke", "partial") and staff["role"] != "admin":
        raise HTTPException(403, "撤销处罚需要 admin 角色")
    if outcome != "need_evidence":
        if c["status"] not in ("pending_review", "needs_evidence"):
            raise HTTPException(409, "该申诉已处理")
        try:  # Aris 2026-12-06 决策 5：重处罚申诉强制双人独立盲审，申诉每一票都不能是原定案人员
            reviewops.vote(c, actor(staff), staff["role"], outcome, "", body.penalty if outcome == "partial" else "", body.reason)
        except reviewops.NeedsMore as e:
            return {"ok": True, "pending": e.info}
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))
    try:
        rules.resolve_appeal(cid, actor(staff), outcome in ("revoke", "partial"),
                             body.reason or rules.APPEAL_OUTCOMES.get(outcome, ""), outcome, body.penalty)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except rules.ExecutionBlocked as e:
        raise HTTPException(409, f"执行前安全检查未通过：{e}")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/admin/api/cases/{cid}/rerun")
def case_rerun(cid: int, staff: dict = Depends(perm("case.review"))):
    staff_access.check_object(staff, "case", cid)
    c = _case_or_404(cid)
    if c["kind"] != "report" or not rules.claim(cid, ("pending_review", "needs_evidence"), "received"):
        raise HTTPException(409, "只有待审核的举报可以重新研判")
    rules.audit(cid, actor(staff), "重新研判")
    rules.process_async(cid)
    return {"ok": True}


class ReportIn(BaseModel):
    reporter: str
    target: str
    reason: str
    type: str = ""


@app.post("/admin/api/reports", dependencies=[Depends(perm("case.review"))])
def simulate_report(body: ReportIn):
    """后台模拟一条举报（测试用）。"""
    if not community.get_user(body.reporter):
        raise HTTPException(400, "举报人不存在")
    c = rules.create_case(body.reporter, None, body.target, body.reason, None, body.type)
    rules.process_async(c["id"])
    return {"ok": True, "id": c["id"], "no": c["no"]}


@app.get("/admin/api/rules", dependencies=[Depends(perm("rules.read"))])
def get_rules():
    return rules.load_cfg()


@app.put("/admin/api/rules")
def put_rules(cfg: dict, staff: dict = Depends(require_admin)):
    from . import sandbox
    with rules._auto_lock:
        old = rules.load_cfg()
        if cfg.get("auto_actions_paused", False) != old.get("auto_actions_paused", False):
            raise HTTPException(409, "急停状态只能通过运维入口修改")
        protected = ("mode", "auto_punish_authorized", "auto_enabled_scenes", "fusion",
                     "heavy_penalties", "light_penalties", "high_risk_scenarios", "auto_daily_cap_per_user",
                     "injection_force_human", "release_requires_experiment")
        if config.strict() and any(cfg.get(key) != old.get(key) for key in protected):
            raise HTTPException(403, "生效决策设置需要独立的部署授权")
        try:
            sandbox.new_rules_must_shadow(old.get("registry", []), cfg.get("registry", []))
            rules.save_cfg(cfg)
        except (ValueError, TypeError, AttributeError) as e:
            raise HTTPException(400, f"配置有误：{e}")
    changed = sorted(k for k in set(old) | set(cfg) if old.get(k) != cfg.get(k))
    rules.audit(0, actor(staff), "修改规则配置", {"changed": changed, "mode": cfg.get("mode"),
                                                 "auto_enabled_scenes": cfg.get("auto_enabled_scenes")})
    return {"ok": True}


# ---------------- 规则管理中心（V0.2 注册表） ----------------
class RuleModeIn(BaseModel):
    execution_mode: str = ""
    enabled: bool | None = None
    note: str = ""


class RuleRollbackIn(BaseModel):
    version: int
    note: str = ""


@app.get("/admin/api/registry", dependencies=[Depends(perm("rules.registry"))])
def registry(days: int = 30):
    cfg = rules.load_cfg()
    reg = cfg.get("registry", [])
    st = ruleset.hit_stats(days)
    out = []
    for r in reg:
        s = st.get(r["rule_id"], {})
        out.append({**r, "conditions_text": ruleset.describe(r["conditions"]), "exclusions_text": ruleset.describe(r["exclusions"])
                    if r["exclusions"] else "", "hits": s})
    return {"rules": out, "conflicts": ruleset.static_conflicts(reg), "rules_version": rules.rules_version(cfg), "days": days}


@app.get("/admin/api/registry/{rule_id}/versions", dependencies=[Depends(perm("rules.registry"))])
def registry_versions(rule_id: str):
    return ruleset.versions(rule_id)


def _update_rule(rule_id: str, fn, actor_: str, note: str):
    with rules._auto_lock:
        return _update_rule_locked(rule_id, fn, actor_, note)


def _update_rule_locked(rule_id: str, fn, actor_: str, note: str):
    cfg = rules.load_cfg()
    reg = cfg.get("registry", [])
    i = next((k for k, r in enumerate(reg) if r["rule_id"] == rule_id), None)
    if i is None:
        raise HTTPException(404, "没有这条规则")
    ruleset.ensure_baseline(reg)
    old = reg[i]
    try:
        reg[i] = ruleset.bump(old, fn(dict(old)), actor_, note)
        rules.save_cfg(cfg)
    except ValueError as e:
        raise HTTPException(400, str(e))
    rules.audit(0, actor_, "修改规则", {"rule": rule_id, "from_version": old["rule_version"], "to_version": reg[i]["rule_version"],
                                     "mode": [old["execution_mode"], reg[i]["execution_mode"]], "note": note})
    return reg[i]


@app.post("/admin/api/registry/{rule_id}/mode")
def registry_mode(rule_id: str, body: RuleModeIn, staff: dict = Depends(perm("rules.edit"))):
    def fn(r):
        if body.execution_mode:
            if body.execution_mode not in ruleset.MODES:
                raise HTTPException(400, "模式只能是 enforce/shadow/off")
            r["execution_mode"] = body.execution_mode
        if body.enabled is not None:
            r["enabled"] = body.enabled
        return r
    return _update_rule(rule_id, fn, actor(staff), body.note or "切换模式")


@app.post("/admin/api/registry/{rule_id}/rollback")
def registry_rollback(rule_id: str, body: RuleRollbackIn, staff: dict = Depends(perm("rules.edit"))):
    v = next((x for x in ruleset.versions(rule_id) if x["rule_version"] == body.version), None)
    if not v:
        raise HTTPException(404, "没有这个版本")
    return _update_rule(rule_id, lambda r: v["body"], actor(staff), body.note or f"回滚到第 {body.version} 版")


@app.post("/admin/api/sweep")
def run_sweep(staff: dict = Depends(perm("ops.run"))):
    return rules.sweep()


@app.get("/admin/api/audit")
def audit_log(case_id: int | None = None, actor: str = "", staff: dict = Depends(perm("audit.view"))):
    sql, args = "SELECT a.*, c.no FROM audit a LEFT JOIN cases c ON c.id=a.case_id WHERE 1=1", []
    if case_id is not None:
        sql += " AND a.case_id=?"
        args.append(case_id)
    if actor:
        sql += " AND a.actor=?"
        args.append(actor)
    rows = db.q(sql + " ORDER BY a.id DESC LIMIT 500", tuple(args))
    if staff["role"] != "admin":
        for row in rows:
            row["detail"] = "{}"
    return rows


@app.get("/admin/api/community", dependencies=[Depends(require_admin)])
def community_data():
    return {"users": db.q("SELECT * FROM c_users ORDER BY username"),
            "posts": db.q("SELECT * FROM c_posts ORDER BY created_at"),
            "messages": db.q("SELECT * FROM c_messages ORDER BY created_at"),
            "violations": db.q("SELECT * FROM c_violations ORDER BY id DESC"),
            "notifications": db.q("SELECT * FROM c_notifications ORDER BY id DESC LIMIT 100")}


@app.on_event("startup")
def _startup():
    rules.requeue_pending()
    from . import scheduler
    scheduler.start()  # 定时备份（默认关）、SLA 超时升级、告警外发（默认不发）


@app.get("/health")
def health():
    from .version import VERSION
    return {"ok": True, "version": VERSION, "chunks": len(INDEX.chunks), "llm": bool(config.LLM_API_KEY), "demo": config.DEMO_MODE,
            "setup_required": config.needs_setup()}


# ---------------- 评估：评测结果 ----------------
EVAL_DIR = config.DATA_DIR / "eval" / "runs"


def _eval_run_dir(name: str):
    d = (EVAL_DIR / name).resolve()
    if EVAL_DIR.resolve() not in d.parents or not (d / "summary.json").exists():
        raise HTTPException(404, "没有这一轮评测")
    return d


@app.get("/admin/api/eval/runs", dependencies=[Depends(require_admin)])
def eval_runs():
    out = []
    if EVAL_DIR.exists():
        for d in sorted(EVAL_DIR.iterdir(), reverse=True):
            f = d / "summary.json"
            if f.exists():
                s = json.loads(f.read_text(encoding="utf-8"))
                out.append({"name": d.name, "meta": s.get("meta", {}), "total": s.get("total", {}), "fake": s.get("fake")})
    return out


@app.get("/admin/api/eval/runs/{name}", dependencies=[Depends(require_admin)])
def eval_run(name: str):
    return json.loads((_eval_run_dir(name) / "summary.json").read_text(encoding="utf-8"))


@app.get("/admin/api/eval/runs/{name}/rows", dependencies=[Depends(require_admin)])
def eval_rows(name: str, scene: str = "", trap: str = "", only_wrong: bool = True, limit: int = 200):
    d = _eval_run_dir(name)
    rows = [json.loads(l) for l in (d / "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = [r for r in rows if "error" not in r and (not scene or r["scene"] == scene)
            and (not trap or (r["trap"] or "（无陷阱）") == trap) and (not only_wrong or r["pred"] != r["label"])]
    return rows[:limit]


@app.get("/admin/api/eval/runs/{name}/sample/{sid}", dependencies=[Depends(require_admin)])
def eval_sample(name: str, sid: str):
    d = _eval_run_dir(name)
    meta = json.loads((d / "summary.json").read_text(encoding="utf-8")).get("meta", {})
    src = (config.SERVER_DIR / meta.get("samples", "")).resolve()
    if config.SERVER_DIR.resolve() not in src.parents or not src.exists():
        raise HTTPException(404, "找不到样本文件")
    for line in src.read_text(encoding="utf-8").splitlines():
        if line.strip() and f'"{sid}"' in line:
            s = json.loads(line)
            if str(s.get("id")) == sid:
                return s
    raise HTTPException(404, "找不到这条样本")


# ================= V0.4–V0.9 后台接口 =================
from .admin_v1 import router as _v1_router  # noqa: E402

app.include_router(_v1_router)

# ================= V2 Batch 2：数据接入 / 标注 / 数据集 / 评测 =================
from .admin_v2 import router as _v2_router  # noqa: E402

app.include_router(_v2_router)

# ================= V2 Batch 3：生命周期 / 风险事件 / 接口注册 =================
from .admin_v3 import router as _v3_router  # noqa: E402

app.include_router(_v3_router)

# ================= V2 Batch 4：规则编排 / 衍生特征 / 初筛调度 =================
from .admin_v4 import router as _v4_router  # noqa: E402

app.include_router(_v4_router)

# ================= V2 Batch 5：训练任务 / 知识库治理 / 大模型治理 =================
from .admin_v5 import router as _v5_router  # noqa: E402

app.include_router(_v5_router)

# ================= V2 Batch 6：工作流编排 / 融合决策与证据 / 处罚矩阵与执行 =================
from .admin_v6 import router as _v6_router  # noqa: E402

app.include_router(_v6_router)

# ================= V2 Batch 7：审核调度与质检 / 策略实验 / 驾驶舱 / 数据范围与容灾 =================
from .admin_v7 import router as _v7_router  # noqa: E402

app.include_router(_v7_router)

# ================= V2.1：业务平台（租户）与回推队列 =================
from .admin_v21 import router as _v21_router  # noqa: E402

app.include_router(_v21_router)

# ================= V2.1 P3：标准化业务事件接入（业务平台 → 我们，签名 + 幂等） =================
from .events_api import router as _events_router  # noqa: E402

app.include_router(_events_router)

# ================= V2.1 P5：演示模式（DEMO_MODE=1，不调用模型、单独数据目录） =================
if config.DEMO_MODE:
    from . import demo as _demo  # noqa: E402

    _demo.install()
    _demo.mount(app)

    @app.on_event("startup")
    def _demo_seed():
        _demo.seed()

# ================= V2.1 P6：首次启动配置向导（只在没有任何后台口令时出现，只接受本机访问） =================
from . import setup_wizard as _setup  # noqa: E402

app.include_router(_setup.router)


@app.on_event("startup")
def _setup_code():
    if _setup.active():
        _setup.new_code()

# ================= V2.1 P9：所有模块的建表 / 加列都已完成，记录数据结构版本 =================
db.mark_schema_current()
