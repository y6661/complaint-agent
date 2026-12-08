"""V2 Batch 3 后台接口：统一版本生命周期与发布审批、变更审计、临时授权、风险事件中心、接口注册中心。"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import capabilities, db, events, lifecycle, plan_ab, platforms, rbac, rules, staff_access
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


def can_fn(staff: dict):
    return lambda p: (rbac.can(staff["role"], p) or staff_access.has_grant(staff["name"], p)) and not staff_access.scope_denies(staff, p)


def _audit(staff: dict, action: str, detail):
    rules.audit(0, actor(staff), action, detail)


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _kind_perm(staff: dict, kind: str):
    need = lifecycle.KINDS.get(kind)
    if not need:
        raise HTTPException(400, f"未知对象类型 {kind}")
    if not can_fn(staff)(need):
        raise HTTPException(403, f"创建或提交 {kind} 需要权限 {need}")


# ---------------- 统一版本生命周期 ----------------
class ObjIn(BaseModel):
    kind: str
    key: str
    spec: dict
    reason: str = ""
    depends_on: List[List[str]] = []


class SpecIn(BaseModel):
    spec: dict
    reason: str = ""


class TransIn(BaseModel):
    to: str
    reason: str = ""
    ticket: str = ""
    canary_percent: int = 0
    password: str = ""


class RollbackIn(BaseModel):
    kind: str
    key: str
    reason: str = ""
    password: str = ""


class PauseIn(BaseModel):
    kind: str
    key: str
    paused: bool = True
    reason: str = ""


@router.get("/governance/objects")
def gov_list(kind: str = "", status: str = "", staff: dict = Depends(perm("release.read"))):
    return {"objects": lifecycle.listing(kind, status), "kinds": lifecycle.KINDS, "states": lifecycle.STATE_CN,
            "transitions": {k: sorted(v) for k, v in lifecycle.TRANSITIONS.items()}}


@router.get("/governance/objects/{oid}")
def gov_get(oid: int, staff: dict = Depends(perm("release.read"))):
    o = lifecycle.get(oid)
    if not o:
        raise HTTPException(404, "对象不存在")
    return {**o, "approvals": lifecycle.approvals(oid), "history": lifecycle.history(o["kind"], o["key"]),
            "checks_preview": lifecycle.run_checks(o)}


@router.post("/governance/objects")
def gov_create(body: ObjIn, staff: dict = Depends(perm("release.submit"))):
    _kind_perm(staff, body.kind)
    o = _call(lifecycle.create, body.kind, body.key, body.spec, actor(staff), body.reason,
              [tuple(x[:2]) for x in body.depends_on if len(x) >= 2])
    _audit(staff, "新建版本", {"kind": o["kind"], "key": o["key"], "version": o["version"]})
    return o


@router.put("/governance/objects/{oid}")
def gov_edit(oid: int, body: SpecIn, staff: dict = Depends(perm("release.submit"))):
    o = lifecycle.get(oid)
    if not o:
        raise HTTPException(404, "对象不存在")
    _kind_perm(staff, o["kind"])
    return _call(lifecycle.update_draft, oid, body.spec, actor(staff), body.reason)


@router.post("/governance/objects/{oid}/transition")
def gov_transition(oid: int, body: TransIn, staff: dict = Depends(perm("release.read"))):
    o = lifecycle.get(oid)
    if not o:
        raise HTTPException(404, "对象不存在")
    need = lifecycle.APPROVAL.get((o["status"], body.to))
    if not need:
        if not can_fn(staff)("release.submit"):
            raise HTTPException(403, "需要权限 release.submit")
        _kind_perm(staff, o["kind"])
    if body.to == "production":
        staff_access.step_up(staff, body.password)
    res = _call(lifecycle.transition, oid, body.to, actor(staff), can_fn(staff), body.reason, body.ticket, body.canary_percent)
    _audit(staff, "版本状态变更", {"kind": o["kind"], "key": o["key"], "version": o["version"], "from": o["status"], "to": body.to})
    return res


@router.post("/governance/rollback")
def gov_rollback(body: RollbackIn, staff: dict = Depends(perm("release.production"))):
    staff_access.step_up(staff, body.password)
    res = _call(lifecycle.rollback, body.kind, body.key, actor(staff), can_fn(staff), body.reason)
    _audit(staff, "版本回滚", {"kind": body.kind, "key": body.key, "to_version": res["version"]})
    return res


@router.post("/governance/pause")
def gov_pause(body: PauseIn, staff: dict = Depends(perm("release.pause"))):
    res = _call(lifecycle.pause, body.kind, body.key, body.paused, actor(staff), body.reason)
    _audit(staff, "暂停版本" if body.paused else "恢复版本", {"kind": body.kind, "key": body.key})
    return res


@router.get("/governance/changes")
def gov_changes(kind: str = "", key: str = "", staff: dict = Depends(perm("changes.read"))):
    return {"changes": lifecycle.changes(kind, key)}


# ---------------- 临时授权 ----------------
class GrantIn(BaseModel):
    name: str
    perm: str
    hours: int = 8
    reason: str
    password: str = ""


@router.get("/grants")
def grant_list(staff: dict = Depends(perm("grant.manage"))):
    return {"grants": staff_access.grants(False), "perms": sorted(rbac.PERMS)}


@router.post("/grants")
def grant_add(body: GrantIn, staff: dict = Depends(perm("grant.manage"))):
    staff_access.step_up(staff, body.password)
    g = _call(staff_access.grant, body.name, body.perm, staff, body.hours, body.reason)
    lifecycle.log(actor(staff), "grant", body.name, None, "grant", None, g, body.reason)
    _audit(staff, "临时授权", {"name": body.name, "perm": body.perm, "expires_at": g["expires_at"]})
    return g


@router.post("/grants/{gid}/revoke")
def grant_revoke(gid: int, staff: dict = Depends(perm("grant.manage"))):
    staff_access.revoke_grant(gid)
    _audit(staff, "撤销临时授权", {"id": gid})
    return {"ok": True}


# ---------------- 风险事件中心 ----------------
class EventIn(BaseModel):
    subject_type: str
    subject_id: str
    description: str
    labels: List[str] = []
    severity: str = "normal"


class EventOp(BaseModel):
    case_id: Optional[int] = None
    into: Optional[int] = None
    reason: str = ""


@router.get("/events")
def event_list(mode: str = "", source: str = "", status: str = "", subject: str = "", q: str = "", platform: str = "",
               staff: dict = Depends(perm("event.read"))):
    events.sync_cases()
    return {"events": events.search(mode, source, status, subject, q, platform=platform), "stats": events.stats(), "sources": events.SOURCES}


def _review_platform(platform, staff):
    if (not platforms.ID_RE.fullmatch(platform) or not staff_access.platform_allowed(staff, platform)
            or platforms.get(platform) is None):
        raise HTTPException(404, "业务平台不存在")


@router.get("/plan-ab/reviews")
def plan_ab_reviews(platform: str, limit: int = Query(50, ge=1, le=200),
                    staff: dict = Depends(perm("event.read"))):
    _review_platform(platform, staff)
    return {"events": db.q(
        """SELECT no,subject_id,status,created_at FROM risk_events
           WHERE platform_id=? AND source=? ORDER BY id DESC LIMIT ?""",
        (platform, plan_ab.SOURCE, limit))}


@router.get("/plan-ab/reviews/{no}")
def plan_ab_review(no: str, platform: str, staff: dict = Depends(perm("event.read"))):
    _review_platform(platform, staff)
    row = plan_ab.review_row(platform, no)
    row["can_supplement"] = (can_fn(staff)("event.manage") and plan_ab.aggregates_enabled(platform)
                             and row["status"] in ("open", "linked")
                             and "metric" in row["evidence"].get("alert", {})
                             and len(row["evidence"].get("followups", [])) < plan_ab.MAX_FOLLOWUPS)
    return {**row, "logs": events.logs(row["id"])}


class PlanABSupplementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=0, le=plan_ab.MAX_FOLLOWUPS)
    observations: dict


@router.post("/plan-ab/reviews/{no}/supplements")
def plan_ab_supplement(no: str, platform: str, body: PlanABSupplementIn,
                       staff: dict = Depends(perm("event.manage"))):
    _review_platform(platform, staff)
    if not can_fn(staff)("event.read"):
        raise HTTPException(403, "补证需要风险事件读取权限")
    return _call(plan_ab.supplement, platform, no, body.expected_revision, body.observations, actor(staff))


@router.get("/events/{eid}")
def event_get(eid: int, staff: dict = Depends(perm("event.read"))):
    e = events.get(eid)
    if not e:
        raise HTTPException(404, "事件不存在")
    return {**e, "logs": events.logs(eid)}


@router.post("/events")
def event_add(body: EventIn, staff: dict = Depends(perm("event.manage"))):
    if body.subject_type not in ("user", "content", "message", "other"):
        raise HTTPException(400, "对象类型只能是 user / content / message / other")
    e = _call(events.add, "passive", "manual", body.subject_type, body.subject_id, {"description": body.description[:2000]},
              actor(staff), body.labels[:10], body.severity)
    if not e:
        raise HTTPException(409, "相同事件已存在")
    _audit(staff, "人工提交风险事件", {"no": e["no"]})
    return e


@router.post("/events/{eid}/link")
def event_link(eid: int, body: EventOp, staff: dict = Depends(perm("event.manage"))):
    return _call(events.link, eid, int(body.case_id or 0), actor(staff))


@router.post("/events/{eid}/merge")
def event_merge(eid: int, body: EventOp, staff: dict = Depends(perm("event.manage"))):
    return _call(events.merge, eid, int(body.into or 0), actor(staff))


@router.post("/events/{eid}/close")
def event_close(eid: int, body: EventOp, staff: dict = Depends(perm("event.manage"))):
    return _call(events.close, eid, actor(staff), body.reason)


@router.post("/events/patrol")
def event_patrol(staff: dict = Depends(perm("event.patrol"))):
    res = events.patrol(actor(staff))
    _audit(staff, "主动巡检", res)
    return res


# ---------------- 接口注册中心 ----------------
class InvokeIn(BaseModel):
    args: dict = {}


@router.get("/capabilities")
def cap_list(staff: dict = Depends(perm("capability.read"))):
    return {"capabilities": capabilities.listing()}


@router.post("/capabilities/{name}/invoke")
def cap_invoke(name: str, body: InvokeIn, staff: dict = Depends(perm("capability.read"))):
    """后台试调用：只允许只读能力（写操作、处罚、模型费用都不能从这里触发）。"""
    cap = capabilities.REGISTRY.get(name)
    if not cap:
        raise HTTPException(404, "未登记的能力")
    if cap.side_effect != "read":
        raise HTTPException(403, "后台只能试调用只读能力")
    try:
        res = capabilities.invoke(name, body.args, {"caller": actor(staff), "can": can_fn(staff)})
    except capabilities.CapabilityError as e:
        raise HTTPException(403 if e.code == "forbidden" else 400, str(e))
    _audit(staff, "试调用能力", {"name": name, "ok": res["ok"]})
    return res

