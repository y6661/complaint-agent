"""V2 Batch 4 后台接口：规则可视化编排（No.005）、衍生特征（No.004）的试跑。

创建、提交、审批、发布都走 /admin/api/governance/*（统一生命周期，见 admin_v3）。这里只提供编辑器选项和不写库的试跑。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import db, derived, rule_publish, triage
from .auth_deps import perm

router = APIRouter(prefix="/admin/api")


class RulePreviewIn(BaseModel):
    key: str
    spec: dict


class DerivedPreviewIn(BaseModel):
    spec: dict


@router.get("/rules/palette")
def rules_palette(staff: dict = Depends(perm("rules.read"))):
    return {**rule_publish.palette(), "derived_ops": derived.OPS_CN, "derived_types": derived.TYPES,
            "triage_defaults": triage.DEFAULTS, "triage_config": triage.config()}


@router.post("/rules/preview")
def rules_preview(body: RulePreviewIn, staff: dict = Depends(perm("rules.sandbox"))):
    try:
        return rule_publish.preview(body.spec, body.key)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/derived/preview")
def derived_preview(body: DerivedPreviewIn, staff: dict = Depends(perm("rules.sandbox"))):
    spec = body.spec
    try:
        derived.validate(spec, spec.get("name", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    rows = []
    for r in db.q("SELECT prescreen FROM cases WHERE kind='report' AND prescreen!='{}' ORDER BY id DESC LIMIT 500"):
        f = json.loads(r["prescreen"] or "{}").get("features") or {}
        if f:
            rows.append(f)
    return {"level": derived.level(spec), "refs": sorted(derived.refs(spec["expr"])), **derived.preview(spec, rows)}
