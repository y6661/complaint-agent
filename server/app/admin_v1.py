"""后台接口（V0.4–V0.9）：看板、风险资产/词库、规则沙箱、特征、向量知识库、模型、标注、实验、LLM 成本、运维。

所有写操作按权限点授权（rbac.py）并写审计（audit 表，case_id=0 表示系统级操作）。
"""
from __future__ import annotations

import json
import subprocess
import sys
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from . import assets, config, db, decision, executions, featurereg, labels, llm, metrics, ml, rbac, rules, sandbox, staff_access, vectors
from .main import actor, admin_only, perm

router = APIRouter(prefix="/admin/api")


def _audit(staff: dict, action: str, detail):
    rules.audit(0, actor(staff), action, detail)


def _400(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------- 看板 ----------------
@router.get("/dashboard", dependencies=[Depends(admin_only)])
def dashboard():
    fu = metrics.funnel(metrics.from_db())
    q = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM cases WHERE kind='report' GROUP BY status")}
    cfg = rules.load_cfg()
    return {
        "funnel": fu, "status": q,
        "queues": {"pending_review": q.get("pending_review", 0), "needs_evidence": q.get("needs_evidence", 0),
                   "appeals": db.one("SELECT COUNT(*) n FROM cases WHERE kind='appeal' AND status='pending_review'")["n"],
                   "assets_pending": db.one("SELECT COUNT(*) n FROM risk_assets WHERE status='pending'")["n"],
                   "labels_need_second": len(labels.queue("need_second", 500)), "labels_disputed": len(labels.queue("disputed", 500))},
        "llm": llm.cost_stats(30),
        "routing": decision.shadow_report(30),
        "models": {k: {"active": v.get("active"), "versions": len(v.get("versions", []))} for k, v in ml.registry()["models"].items()},
        "vectors": vectors.stats(),
        "mode": cfg.get("mode"), "auto_actions_paused": cfg.get("auto_actions_paused", False),
        "auto_punish_authorized": cfg.get("auto_punish_authorized", False),
        "executions_failed": db.one("SELECT COUNT(*) n FROM executions WHERE status IN ('compensated','started')")["n"],
    }


@router.get("/roles", dependencies=[Depends(admin_only)])
def roles():
    return {"roles": [{"role": r, "name": rbac.ROLE_CN[r]} for r in rbac.ROLES], "perms": rbac.matrix()}


# ---------------- 风险资产 / 词库 ----------------
class AssetIn(BaseModel):
    type: str
    value: str
    list: str = "watch"
    category: str = ""
    scenes: List[str] = []
    variants: List[str] = []
    exclude_context: str = ""
    evidence: str = ""
    confidence: float = 0.5
    expires_at: str = ""
    approve: bool = False


class ReviewIn(BaseModel):
    approve: bool
    note: str = ""


class ImportIn(BaseModel):
    data: str
    fmt: str = "json"


@router.get("/assets", dependencies=[Depends(perm("assets.read"))])
def asset_list(type: str = "", list: str = "", status: str = "", q: str = ""):
    st = {s["asset_id"]: s for s in assets.stats()}
    rows = assets.listing(type, list, status, q)
    for r in rows:
        r["stats"] = st.get(r["id"])
    return {"assets": rows, "types": assets.TYPES, "lists": assets.LISTS}


@router.post("/assets")
def asset_add(body: AssetIn, staff: dict = Depends(perm("assets.edit"))):
    d = body.model_dump()
    d["approve"] = bool(d["approve"] and staff["role"] == "admin")  # 只有 admin 可以新增即生效
    a = _400(assets.add, {**d, "source": "manual"}, actor(staff))
    _audit(staff, "新增风险资产", {"id": a["id"], "type": a["type"], "list": a["list"], "status": a["status"]})
    return a


@router.post("/assets/{aid}")
def asset_update(aid: int, body: dict, staff: dict = Depends(perm("assets.edit"))):
    a = _400(assets.update, aid, body, actor(staff), body.get("note", ""))
    _audit(staff, "修改风险资产", {"id": aid, "changes": sorted(body)})
    return a


@router.post("/assets/{aid}/review")
def asset_review(aid: int, body: ReviewIn, staff: dict = Depends(perm("assets.review"))):
    a = assets.get(aid)
    if a and a["created_by"] == actor(staff) and a["source"] in ("manual", "import"):
        raise HTTPException(400, "不能审核自己提交的资产（需要另一人复核）")
    a = _400(assets.review, aid, body.approve, actor(staff), body.note)
    _audit(staff, "审核风险资产", {"id": aid, "approve": body.approve})
    return a


@router.get("/assets/{aid}/history", dependencies=[Depends(perm("assets.read"))])
def asset_history(aid: int):
    return assets.history(aid)


@router.post("/assets/{aid}/rollback")
def asset_rollback(aid: int, body: dict, staff: dict = Depends(perm("assets.edit"))):
    a = _400(assets.rollback, aid, int(body.get("version", 0)), actor(staff))
    _audit(staff, "回滚风险资产", {"id": aid, "version": body.get("version")})
    return a


@router.get("/assets-export", dependencies=[Depends(perm("assets.edit"))])
def asset_export(fmt: str = "json"):
    return PlainTextResponse(assets.export(fmt), media_type="text/csv" if fmt == "csv" else "application/json")


@router.post("/assets-import")
def asset_import(body: ImportIn, staff: dict = Depends(perm("assets.edit"))):
    r = _400(assets.import_, body.data, body.fmt, actor(staff))
    _audit(staff, "导入风险资产（待审核）", {k: r[k] for k in ("imported", "skipped")})
    return r


# ---------------- 规则沙箱 / 特征 ----------------
class SandboxIn(BaseModel):
    rule: dict
    limit: int = 500


@router.post("/registry/sandbox")
def registry_sandbox(body: SandboxIn, staff: dict = Depends(perm("rules.sandbox"))):
    reg = {r["rule_id"]: r for r in rules.load_cfg().get("registry", [])}
    return _400(sandbox.run, body.rule, min(body.limit, 5000), reg.get(body.rule.get("rule_id")))


@router.get("/features", dependencies=[Depends(admin_only)])
def features():
    reg = rules.load_cfg().get("registry", [])
    from . import ruleset
    used: dict = {}
    for r in reg:
        for fn in ruleset.features_used(r["conditions"]) | ruleset.features_used(r["exclusions"]):
            used.setdefault(fn, []).append(r["rule_id"])
    rows = featurereg.listing()
    for r in rows:
        r["used_by"] = used.get(r["name"], []) if not r["name"].endswith("*") else \
            sorted({x for k, v in used.items() if k.startswith(r["name"][:-1]) for x in v})
        r["leaky"] = r["name"] in ml.LEAKY
    return {"version": featurereg.VERSION, "features": rows}


# ---------------- 向量知识库 ----------------
class VecIn(BaseModel):
    kb: str
    text: str
    label: str = ""
    scene: str = ""
    rule_id: str = ""
    expires_at: str = ""


@router.get("/vectors", dependencies=[Depends(perm("kb.read"))])
def vec_stats():
    return {"kbs": vectors.KBS, "stats": vectors.stats(), "embedder": vectors.embedder().name}


@router.get("/vectors/{kb}", dependencies=[Depends(perm("kb.read"))])
def vec_list(kb: str, q: str = ""):
    return vectors.listing(kb, q)


@router.post("/vectors")
def vec_add(body: VecIn, staff: dict = Depends(perm("kb.edit"))):
    i = _400(vectors.add, body.kb, body.text, label=body.label, scene=body.scene, rule_id=body.rule_id, added_by=actor(staff),
             expires_at=body.expires_at, data_source="imported", status="pending")
    _audit(staff, "向量知识库新增", {"kb": body.kb, "id": i})
    return {"id": i}


@router.post("/vectors/item/{item_id}/status")
def vec_status(item_id: int, body: dict, staff: dict = Depends(perm("kb.edit"))):
    _400(vectors.set_status, item_id, body.get("status", ""), actor(staff))
    _audit(staff, "向量知识库条目状态", {"id": item_id, "status": body.get("status")})
    return {"ok": True}


@router.post("/vectors-reindex")
def vec_reindex(staff: dict = Depends(perm("kb.edit"))):
    r = vectors.reindex()
    _audit(staff, "向量库重建索引", r)
    return r


@router.post("/vectors-policy-reload")
def vec_policy(staff: dict = Depends(perm("kb.edit"))):
    n = vectors.ingest_policy(config.KNOWLEDGE_DIR)
    _audit(staff, "重建政策知识库", {"chunks": n})
    return {"chunks": n}


@router.get("/vectors-search", dependencies=[Depends(perm("kb.read"))])
def vec_search(q: str, mode: str = "hybrid", kb: str = "", k: int = 8):
    return vectors.search(q, (kb,) if kb else vectors.KBS, min(k, 50), mode if mode in ("bm25", "vector", "hybrid") else "hybrid")


# ---------------- 模型 ----------------
class ModelStatusIn(BaseModel):
    version: str
    status: str
    note: str = ""


@router.get("/ml-backends", dependencies=[Depends(admin_only)])
def ml_backends():
    return {"libs": ml.backends(), "embedder": vectors.embedder().name}


@router.get("/models", dependencies=[Depends(admin_only)])
def model_list():
    out = ml.registry()
    for name, m in out["models"].items():
        for v in m["versions"]:
            mf = ml.MODEL_DIR / name / v["version"] / "meta.json"
            v["meta"] = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
    return out


@router.post("/models/{name}/status")
def model_status(name: str, body: ModelStatusIn, staff: dict = Depends(perm("model.manage"))):
    v = _400(ml.set_status, name, body.version, body.status, actor(staff), body.note)
    _audit(staff, "模型状态变更", {"model": name, "version": body.version, "status": body.status, "note": body.note})
    return v


@router.post("/models/{name}/rollback")
def model_rollback(name: str, staff: dict = Depends(perm("model.manage"))):
    v = _400(ml.rollback, name, actor(staff))
    _audit(staff, "模型回滚", {"model": name, "to": v["version"]})
    return v


@router.get("/models-inferences", dependencies=[Depends(perm("model.manage"))])
def model_inferences(case_id: int = 0, limit: int = 100):
    sql = "SELECT * FROM ml_inferences" + (" WHERE case_id=?" if case_id else "") + " ORDER BY id DESC LIMIT ?"
    return db.q(sql, (case_id, limit) if case_id else (limit,))


@router.get("/anomalies", dependencies=[Depends(perm("model.manage"))])
def anomalies(hours: int = 24):
    return {"burst": ml.burst_anomalies(hours), "clusters": ml.simhash_clusters(max(hours, 24))}


# ---------------- 标注 ----------------
class LabelIn(BaseModel):
    label: str
    scene: str = ""
    rule_id: str = ""
    note: str = ""


@router.get("/labels/queue", dependencies=[Depends(perm("label.read"))])
def label_queue(kind: str = "need_first"):
    return {"items": labels.queue(kind), "agreement": labels.agreement()}


@router.get("/labels/case/{cid}", dependencies=[Depends(perm("label.read"))])
def label_case(cid: int):
    return labels.state(cid)


@router.post("/labels/case/{cid}")
def label_add(cid: int, body: LabelIn, staff: dict = Depends(perm("label.first"))):
    st = _400(labels.add, cid, body.label, actor(staff), body.scene, body.rule_id, body.note)
    _audit(staff, "标注", {"case": cid, "label": body.label})
    return st


@router.post("/labels/case/{cid}/arbitrate")
def label_arbitrate(cid: int, body: LabelIn, staff: dict = Depends(perm("label.arbitrate"))):
    if any(x["labeler"] == actor(staff) and x["round"] == "first" for x in labels.of_case(cid)):
        raise HTTPException(400, "参与过初标的人不能仲裁同一案件")
    st = _400(labels.add, cid, body.label, actor(staff), body.scene, body.rule_id, body.note, arbitration=True)
    if st["final"]:
        vectors.ingest_case(cid, actor(staff))
    _audit(staff, "仲裁", {"case": cid, "label": body.label})
    return st


@router.get("/labels/hard", dependencies=[Depends(perm("label.read"))])
def label_hard():
    return labels.hard_examples()


@router.get("/labels/export", dependencies=[Depends(perm("label.export"))])
def label_export(include_synthetic: bool = False):
    rows = labels.export(include_synthetic)
    return PlainTextResponse("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), media_type="application/x-ndjson")


# ---------------- 实验（回放，不调模型） ----------------
class ExperimentIn(BaseModel):
    name: str
    base_run: str
    patch: dict
    samples: str = "data/samples/samples.jsonl"


@router.get("/experiments", dependencies=[Depends(admin_only)])
def experiments():
    d = config.DATA_DIR / "eval" / "runs"
    out = []
    for run in sorted(d.iterdir()) if d.exists() else []:
        f = run / "results.jsonl"
        if not f.exists():
            continue
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
        rows = [r for r in rows if "error" not in r]
        meta = json.loads((run / "summary.json").read_text(encoding="utf-8")).get("meta", {}) if (run / "summary.json").exists() else {}
        out.append({"name": run.name, "meta": meta, "funnel": metrics.funnel(rows), "quality": metrics.quality(rows)})
    return out


@router.post("/experiments")
def experiment_run(body: ExperimentIn, staff: dict = Depends(perm("experiment.run"))):
    import re
    if not re.fullmatch(r"[\w.-]{3,60}", body.name) or not re.fullmatch(r"[\w.-]{3,60}", body.base_run):
        raise HTTPException(400, "名字只能用字母数字和 . _ -")
    base = config.DATA_DIR / "eval" / "runs" / body.base_run / "results.jsonl"
    samples = (config.SERVER_DIR / body.samples).resolve()
    if not base.exists() or config.SERVER_DIR.resolve() not in samples.parents or not samples.exists():
        raise HTTPException(404, "基线评测或样本文件不存在")
    pdir = config.DATA_DIR / "eval" / "patches"
    pdir.mkdir(parents=True, exist_ok=True)
    pf = pdir / f"{body.name}.json"
    pf.write_text(json.dumps(body.patch, ensure_ascii=False), encoding="utf-8")
    subprocess.Popen([sys.executable, "-m", "tests.eval_samples", str(samples), "--workers", "4", "--replay", str(base),
                      "--patch", str(pf), "--name", "exp-" + body.name], cwd=config.SERVER_DIR,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _audit(staff, "启动策略实验（回放，不调模型）", {"name": body.name, "base": body.base_run, "patch": body.patch})
    return {"started": "exp-" + body.name}


# ---------------- LLM 成本 / 分流 / 执行 / 运维 ----------------
@router.get("/llm/costs", dependencies=[Depends(admin_only)])
def llm_costs(days: int = 30):
    return {"by_purpose": llm.cost_stats(days),
            "fastpath": db.q("""SELECT json_extract(meta,'$.fastpath') kind, COUNT(*) n FROM messages
                                WHERE role='assistant' AND json_extract(meta,'$.fastpath') IS NOT NULL GROUP BY kind""")}


@router.get("/routing/{cid}")
def routing(cid: int, staff: dict = Depends(perm("case.read"))):
    staff_access.check_object(staff, "case", cid)
    return {"routing": decision.log_of(cid), "executions": executions.of_case(cid)}


@router.post("/ops/recover")
def ops_recover(staff: dict = Depends(perm("ops.run"))):
    r = executions.recover(0)
    _audit(staff, "执行恢复", r)
    return r


class PauseIn(BaseModel):
    paused: bool
    note: str = ""


@router.post("/ops/pause")
def ops_pause(body: PauseIn, staff: dict = Depends(perm("ops.pause"))):
    rules.set_pause(body.paused, actor(staff), body.note)
    return {"auto_actions_paused": body.paused}


@router.post("/ops/backup")
def ops_backup(staff: dict = Depends(perm("ops.run"))):
    from . import backup
    p = backup.run()
    _audit(staff, "数据库备份", {"file": p.name})
    return {"file": p.name}
