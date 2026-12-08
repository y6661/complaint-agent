"""V2 Batch 7 后台接口：审核调度与质检（No.013）、黄金集与策略实验（No.014）、驾驶舱与告警（No.015）、
数据范围与容灾（No.016）。审核策略（review_policy）的版本创建 / 审批 / 发布走 /admin/api/governance/*。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import alerting, cockpit, dr, experiments, kpi, opsconfig, reviewops, rules, scheduler, staff_access
from .admin_v3 import can_fn
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------- No.013 ----------------
@router.get("/review/overview")
def review_overview(staff: dict = Depends(perm("review.queue"))):
    return reviewops.summary()


@router.get("/review/queue")
def review_queue(staff: dict = Depends(perm("review.queue"))):
    names = {staff["name"]} if staff["role"] == "reviewer" else None
    items = reviewops.queue(names=names)
    if staff["role"] != "admin":
        sc = (staff_access.get_scope(staff["name"]) or {}).get("scenarios")
        if sc:
            items = [x for x in items if x["scenario"] in sc]
        items = [x for x in items if staff_access.platform_allowed(staff, x.get("platform_id"))]
    return {"items": items, "policy": reviewops.policy()}


@router.get("/review/cases/{cid}/suggest")
def review_suggest(cid: int, staff: dict = Depends(perm("review.assign"))):
    return {"reviewers": _call(reviewops.suggest, cid)}


@router.post("/review/auto-assign")
def review_auto_assign(limit: int = 50, staff: dict = Depends(perm("review.assign"))):
    return {"assigned": reviewops.auto_assign(actor(staff), max(1, min(limit, 500)))}


@router.get("/review/cases/{cid}/votes")
def review_votes(cid: int, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    if not rules.get_case(cid):
        raise HTTPException(404)
    return reviewops.votes_view(cid, staff)


@router.get("/appeals/{cid}/context")
def appeal_context(cid: int, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    return _call(reviewops.appeal_context, cid)


class SampleIn(BaseModel):
    days: int = 30
    per_kind: int = 5
    seed: int | None = None


class JudgeIn(BaseModel):
    passed: bool
    finding: str = ""
    target: str = ""


@router.get("/qa/samples")
def qa_samples(status: str = "", staff: dict = Depends(perm("qa.read"))):
    return {"samples": reviewops.qa_listing(status), "stats": reviewops.qa_stats(), "kinds": reviewops.QA_KINDS,
            "targets": reviewops.TARGETS_CN}


@router.post("/qa/sample")
def qa_sample(body: SampleIn, staff: dict = Depends(perm("qa.sample"))):
    return reviewops.sample(actor(staff), max(1, min(body.days, 365)), max(1, min(body.per_kind, 50)), body.seed)


@router.post("/qa/samples/{sid}/judge")
def qa_judge(sid: int, body: JudgeIn, staff: dict = Depends(perm("qa.judge"))):
    return _call(reviewops.judge, sid, actor(staff), body.passed, body.finding, body.target)


class PromoteIn(BaseModel):
    kind: str
    key: str
    spec: dict


class CloseIn(BaseModel):
    status: str
    note: str = ""


@router.get("/corrections/candidates")
def correction_list(status: str = "", staff: dict = Depends(perm("correction.read"))):
    return {"candidates": reviewops.candidates(status), "targets": reviewops.TARGETS_CN,
            "target_kinds": {k: list(v) for k, v in reviewops.TARGETS.items()}}


@router.post("/corrections/candidates/{kid}/promote")
def correction_promote(kid: int, body: PromoteIn, staff: dict = Depends(perm("correction.manage"))):
    return _call(reviewops.promote, kid, actor(staff), body.kind, body.key, body.spec, can_fn(staff))


@router.post("/corrections/candidates/{kid}/close")
def correction_close(kid: int, body: CloseIn, staff: dict = Depends(perm("correction.manage"))):
    return _call(reviewops.close_candidate, kid, actor(staff), body.status, body.note)


# ---------------- No.014 ----------------
class ExpIn(BaseModel):
    object_id: int
    mode: str
    eval_id: int | None = None
    days: int = 30


class ExpApproveIn(BaseModel):
    approve: bool = True
    note: str = ""


@router.get("/strategy-experiments")
def exp_list(object_id: int | None = None, staff: dict = Depends(perm("experiment.read"))):
    return {"experiments": experiments.listing(object_id), "modes": experiments.MODES, "min_labeled": experiments.MIN_LABELED,
            "release_requires_experiment": rules.load_cfg().get("release_requires_experiment") is True}


@router.post("/strategy-experiments")
def exp_run(body: ExpIn, staff: dict = Depends(perm("experiment.run"))):
    return _call(experiments.run, body.object_id, body.mode, actor(staff), body.eval_id, max(1, min(body.days, 365)))


@router.post("/strategy-experiments/{eid}/approve")
def exp_approve(eid: int, body: ExpApproveIn, staff: dict = Depends(perm("experiment.approve"))):
    return _call(experiments.approve, eid, actor(staff), can_fn(staff), body.approve, body.note)


@router.get("/golden")
def golden_list(staff: dict = Depends(perm("dataset.read"))):
    return {"golden": experiments.golden_sets()}


@router.post("/datasets/{did}/golden")
def golden_mark(did: int, staff: dict = Depends(perm("dataset.manage"))):
    return _call(experiments.mark_golden, did, actor(staff))


@router.get("/golden/leakage")
def golden_leakage(train: int = 0, golden: int = 0, staff: dict = Depends(perm("dataset.read"))):
    return experiments.leakage(train, golden)


# ---------------- No.015 ----------------
@router.get("/cockpit")
def cockpit_overview(days: int = 30, scenario: str = "", rule: str = "", staff: dict = Depends(perm("cockpit.read"))):
    return cockpit.overview(max(1, min(days, 365)), scenario, rule)


@router.get("/cockpit/trend")
def cockpit_trend(days: int = 7, scenario: str = "", rule: str = "", staff: dict = Depends(perm("cockpit.read"))):
    return cockpit.trend(max(1, min(days, 180)), scenario, rule)


@router.get("/cockpit/drill")
def cockpit_drill(kind: str = "human", days: int = 30, scenario: str = "", rule: str = "", staff: dict = Depends(perm("cockpit.read"))):
    return {"kind": kind, "name": cockpit.DRILL.get(kind), "cases": _call(cockpit.drill, kind, max(1, min(days, 365)), scenario, rule)}


@router.get("/cockpit/alerts")
def cockpit_alerts(staff: dict = Depends(perm("cockpit.read"))):
    return {"alerts": cockpit.alerts()}


@router.get("/metrics/dictionary")
def metrics_dictionary(staff: dict = Depends(perm("cockpit.read"))):
    return {"metrics": kpi.METRICS}


# ---------------- No.016 ----------------
class ScopeIn(BaseModel):
    spec: dict | None = None


@router.get("/scopes")
def scope_list(staff: dict = Depends(perm("scope.manage"))):
    return {"scopes": staff_access.scopes(), "keys": staff_access.SCOPE_KEYS, "environments": staff_access.ENVIRONMENTS,
            "staff": sorted(staff_access.staff_table())}


@router.put("/scopes/{name}")
def scope_set(name: str, body: ScopeIn, staff: dict = Depends(perm("scope.manage"))):
    r = _call(staff_access.set_scope, name, body.spec, actor(staff))
    rules.audit(0, actor(staff), "设置数据范围", {"name": name, "spec": body.spec})
    return {"ok": True, "spec": r}


@router.get("/dr/status")
def dr_status(staff: dict = Depends(perm("dr.read"))):
    return dr.status()


@router.post("/dr/backup")
def dr_backup(staff: dict = Depends(perm("dr.run"))):
    m = dr.backup_all(actor(staff))
    return {k: m[k] for k in ("name", "created_at", "row_counts", "seconds", "not_included")} | {"files": len(m["files"])}


@router.post("/dr/{name}/verify")
def dr_verify(name: str, staff: dict = Depends(perm("dr.run"))):
    return _call(dr.verify, name)


@router.post("/dr/{name}/drill")
def dr_drill(name: str, staff: dict = Depends(perm("dr.run"))):
    return _call(dr.drill, name, actor(staff))


@router.post("/dr/{name}/offsite")
def dr_offsite(name: str, staff: dict = Depends(perm("dr.run"))):
    return _call(dr.offsite_copy, name, actor(staff))


@router.post("/dr/{name}/offsite/drill")
def dr_offsite_drill(name: str, staff: dict = Depends(perm("dr.run"))):
    return _call(dr.offsite_drill, name, actor(staff))


@router.post("/dr/{name}/offsite/verify")
def dr_offsite_verify(name: str, staff: dict = Depends(perm("dr.run"))):
    return _call(dr.offsite_verify, name)


# ---------------- Aris 2026-12-06：运维参数、SLA 升级、外部告警 ----------------
class OpsSettingIn(BaseModel):
    value: dict


@router.get("/ops/settings")
def ops_settings(staff: dict = Depends(perm("ops.settings.read"))):
    return {"settings": opsconfig.all_settings(), "sla_tiers": opsconfig.SLA_CN,
            "scheduler": scheduler.runs(20)}


@router.put("/ops/settings/{key}")
def ops_setting_put(key: str, body: OpsSettingIn, staff: dict = Depends(perm("ops.settings"))):
    return {"ok": True, "value": _call(opsconfig.put, key, body.value, actor(staff))}


@router.post("/review/sla/sweep")
def review_sla_sweep(staff: dict = Depends(perm("review.assign"))):
    return {"escalated": reviewops.sla_sweep(actor(staff))}


@router.get("/alerts/channels")
def alert_channels(limit: int = 50, staff: dict = Depends(perm("alert.manage"))):
    return {"channels": alerting.channel_status(), "policy": opsconfig.get("alert_policy"), "outbox": alerting.outbox(limit),
            "state": alerting.db.q("SELECT * FROM alert_state ORDER BY last_seen DESC LIMIT 100")}


@router.post("/alerts/dispatch")
def alert_dispatch(staff: dict = Depends(perm("alert.manage"))):
    r = alerting.dispatch()
    rules.audit(0, actor(staff), "手动外发告警", {"deliveries": r["deliveries"], "active": r["active"]})
    return r
