"""V2.1 后台接口：业务平台（租户）管理与回推队列。

平台密钥只在创建 / 轮换的响应里出现一次，不进审计、不进日志、不落库（由服务器主密钥派生）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import adapters, db, lookup, outbox, platforms
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))


class PlatformIn(BaseModel):
    id: str
    name: str
    callback_url: str = ""
    adapter: str = "pushed"


class PlatformEdit(BaseModel):
    name: str | None = None
    status: str | None = None
    callback_url: str | None = None
    adapter: str | None = None
    config: dict | None = None


@router.get("/platforms")
def platform_list(staff: dict = Depends(perm("platform.read"))):
    counts = {r["platform_id"]: r["n"] for r in db.q("SELECT platform_id, COUNT(*) n FROM cases GROUP BY platform_id")}
    users = {r["platform_id"]: r["n"] for r in db.q("SELECT platform_id, COUNT(*) n FROM c_users GROUP BY platform_id")}
    items = [{**p, "lookup": lookup.get_config(p["id"]), "cases": counts.get(p["id"], 0), "users": users.get(p["id"], 0),
              "adapter_state": adapters.state(p["id"]) if p["adapter"] == "http_readonly" else None} for p in platforms.listing()]
    return {"platforms": items, "login_methods": platforms.login_methods(), "outbox": outbox.stats(), "lookup": lookup.stats()}


@router.post("/platforms")
def platform_create(body: PlatformIn, staff: dict = Depends(perm("platform.manage"))):
    return _call(platforms.create, body.id, body.name, actor(staff), body.callback_url, body.adapter)


@router.post("/platforms/{pid}/rotate")
def platform_rotate(pid: str, staff: dict = Depends(perm("platform.manage"))):
    if pid == platforms.DEFAULT:
        raise HTTPException(400, "默认平台走微信登录与本地数据，没有平台密钥")
    return _call(platforms.rotate, pid, actor(staff))


@router.post("/platforms/{pid}")
def platform_edit(pid: str, body: PlatformEdit, staff: dict = Depends(perm("platform.manage"))):
    if pid == platforms.DEFAULT and body.status == "disabled":
        raise HTTPException(400, "默认平台不能停用")
    return _call(platforms.update, pid, actor(staff), name=body.name, status=body.status, callback_url=body.callback_url,
                 adapter=body.adapter, config_=body.config)


@router.post("/platforms/{pid}/sync")
def platform_sync(pid: str, staff: dict = Depends(perm("platform.manage"))):
    """手动触发只读适配器拉取一次。"""
    return _call(adapters.sync, pid, actor(staff))


@router.get("/platforms/outbox")
def outbox_list(platform: str = "", status: str = "", staff: dict = Depends(perm("platform.read"))):
    return {"items": outbox.listing(platform, status), "stats": outbox.stats()}


@router.post("/platforms/outbox/{oid}/retry")
def outbox_retry(oid: int, staff: dict = Depends(perm("platform.manage"))):
    return _call(outbox.retry, oid, actor(staff))


class LookupIn(BaseModel):
    lookup: dict


@router.post("/platforms/{pid}/lookup")
def platform_lookup(pid: str, body: LookupIn, staff: dict = Depends(perm("platform.manage"))):
    """设置实时回查（研判时按需调用平台只读接口）。令牌只填环境变量名。空对象 = 关闭回查。"""
    return _call(lookup.set_config, pid, body.lookup, actor(staff))


@router.get("/platforms/lookup-calls")
def platform_lookup_calls(platform: str = "", staff: dict = Depends(perm("platform.read"))):
    return {"items": lookup.recent_calls(platform, 200), "stats": lookup.stats(), "agreement": lookup.agreement(platform)}


# ---------------- V2.4 接入引导 ----------------
class PrimaryIn(BaseModel):
    primary: str


class ConnectIn(BaseModel):
    id: str
    name: str = ""
    base_url: str
    token: str = ""
    resources: list[str]
    external_mode: str = "shadow"
    label_map: str = ""


class PrecedentsIn(BaseModel):
    text: str
    platform: str = "default"


@router.get("/onboarding")
def onboarding_status(staff: dict = Depends(perm("platform.read"))):
    from . import onboarding
    return {**onboarding.status(), "pending_batches": onboarding.pending_batches()}


@router.post("/onboarding/agent")
def onboarding_agent(body: PrimaryIn, staff: dict = Depends(perm("platform.manage"))):
    from . import onboarding
    return _call(onboarding.set_primary, body.primary, actor(staff))


@router.post("/onboarding/platform")
def onboarding_platform(body: ConnectIn, staff: dict = Depends(perm("platform.manage"))):
    from . import onboarding
    return _call(onboarding.connect_platform, body.model_dump(), actor(staff))


@router.post("/onboarding/precedents")
def onboarding_precedents(body: PrecedentsIn, staff: dict = Depends(perm("kb.edit"))):
    from . import onboarding
    return _call(onboarding.import_precedents, body.text, actor(staff), body.platform)


@router.post("/onboarding/precedents/{batch}/approve")
def onboarding_precedents_approve(batch: str, staff: dict = Depends(perm("kb.edit"))):
    from . import onboarding
    return _call(onboarding.approve_batch, batch, actor(staff), staff.get("role", ""))
