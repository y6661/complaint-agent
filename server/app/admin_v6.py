"""V2 Batch 6 后台接口：工作流编排（No.010）、融合决策与证据分级（No.011）、处罚矩阵与执行中心（No.012）。

工作流、场景决策矩阵（fusion_matrix）、处罚矩阵（penalty_matrix）的创建 / 审批 / 发布都走 /admin/api/governance/*。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import capabilities, derived, evidence, lifecycle, penalty, rules, staff_access, workflow
from .admin_v3 import can_fn
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


class WfIn(BaseModel):
    spec: dict | None = None
    key: str = ""
    input: dict = {}
    mode: str = "dry_run"


@router.get("/workflows/catalog")
def wf_catalog(staff: dict = Depends(perm("workflow.read"))):
    return {"node_types": workflow.NODE_TYPES, "capabilities": [c.public() for c in capabilities.REGISTRY.values()],
            "ops": derived.OPS_CN,
            "objects": lifecycle.listing("workflow"),
            "note": "写操作和处罚节点每条路径上都必须先经过安全闸门；试跑 / 影子运行不执行写、处罚、大模型节点。"
                    "本系统的发布检查不是产品设计里提到的「八项发布校验」原清单（原清单待确认）。"}


@router.post("/workflows/validate")
def wf_validate(body: WfIn, staff: dict = Depends(perm("workflow.test"))):
    try:
        workflow.validate(body.spec or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    nodes, parents, _ = workflow._graph(body.spec)
    return {"ok": True, "levels": workflow._topo(nodes, parents), "sha": workflow.spec_sha(body.spec)}


@router.post("/workflows/run")
def wf_run(body: WfIn, staff: dict = Depends(perm("workflow.test"))):
    if body.mode not in ("dry_run", "live"):
        raise HTTPException(400, "mode 只能是 dry_run 或 live")
    name, version, spec = body.key, 0, body.spec
    if body.key and not spec:
        o = (lifecycle.active("workflow", body.key) if body.mode == "live"
             else next((x for x in lifecycle.listing("workflow") if x["key"] == body.key), None))
        if not o:
            raise HTTPException(404, "工作流不存在" + ("或没有生产版本" if body.mode == "live" else ""))
        spec, version = o["spec"], o["version"]
    if body.mode == "live":
        if not can_fn(staff)("workflow.live"):
            raise HTTPException(403, "正式运行需要 workflow.live 权限")
        o = lifecycle.active("workflow", body.key) if body.key else None
        if not o or workflow.spec_sha(o["spec"]) != workflow.spec_sha(spec or {}):
            raise HTTPException(400, "正式运行只允许已发布的生产版本")
    if not spec:
        raise HTTPException(400, "缺少工作流规格")
    try:
        return workflow.run(spec, body.input, actor(staff), body.mode, name, version, body.input.get("case_id"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/workflows/runs")
def wf_runs(name: str = "", staff: dict = Depends(perm("workflow.read"))):
    return {"runs": workflow.runs(name)}


@router.get("/fusion/overview")
def fusion_overview(days: int = 30, staff: dict = Depends(perm("fusion.read"))):
    return {"levels": evidence.LEVELS, "principles": evidence.PRINCIPLES, "outcomes": evidence.OUTCOMES, "outcome_cn": evidence.OUTCOME_CN,
            "scenes": lifecycle.listing("fusion_matrix"), "summary": evidence.summary(max(1, min(days, 365))),
            "note": "F01–F99 的含义由运营配置，系统不预置；没有配置的场景按通用原则。融合层只决定下一步去向，不执行处罚。"}


@router.get("/cases/{cid}/decisions")
def case_decisions(cid: int, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    c = rules.get_case(cid)
    if not c:
        raise HTTPException(404)
    return {"records": evidence.records(cid), "current": evidence.assess(c, c.get("verdict"), c.get("verification"))}


@router.get("/penalty/overview")
def penalty_overview(staff: dict = Depends(perm("penalty.read"))):
    cfg = rules.load_cfg()
    return {"actions": penalty.actions(cfg), "matrices": {r: {"name": v["name"], **penalty.matrix_for(cfg, r)} for r, v in cfg["rules"].items()},
            "objects": lifecycle.listing("penalty_matrix"), "factors": {"up": penalty.FACTORS_UP, "down": penalty.FACTORS_DOWN},
            "switches": {"auto_punish_authorized": cfg.get("auto_punish_authorized") is True, "mode": cfg.get("mode"),
                         "auto_actions_paused": bool(cfg.get("auto_actions_paused"))}}


@router.get("/executions")
def executions_list(staff: dict = Depends(perm("execution.read"))):
    return {"executions": penalty.listing()}


@router.post("/executions/{eid}/verify")
def executions_verify(eid: int, staff: dict = Depends(perm("execution.read"))):
    return penalty.verify_result(eid)
