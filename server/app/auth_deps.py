"""后台会话与权限依赖，供应用入口和路由模块共享。"""
from __future__ import annotations

from fastapi import Depends, Header, HTTPException, Request

from . import config, platforms, rbac, staff_access

# 用户 token 的签名密钥：存在 data/ 下，首次启动自动生成
SECRET = platforms.server_secret()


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
