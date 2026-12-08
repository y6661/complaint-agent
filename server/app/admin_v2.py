"""V2 Batch 2 后台接口：数据接入、样本标注、数据集、评测、质量报告。

权限沿用 Batch 1 的权限点模式（main.perm），所有写操作写审计（case_id=0）。
这些接口只处理导入的历史样本，不碰案件、处罚和主决策流程。
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import datasets, db, evaluation, ingest, quality, rbac, rules, sample_labels
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


def _audit(staff: dict, action: str, detail):
    rules.audit(0, actor(staff), action, detail)


def _400(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------- 数据接入 ----------------
class IngestIn(BaseModel):
    connector: str = "mock"        # mock | file | http
    file: str = ""                 # file：data/imports/ 下的文件名
    data_source: str = "synthetic"  # file：synthetic | real（真实论坛导出须显式声明）
    limit: int = 500


@router.post("/data/ingest")
def data_ingest(body: IngestIn, staff: dict = Depends(perm("data.ingest"))):
    conn = _400(ingest.connector_for, body.connector, body.file, body.data_source)
    try:
        res = ingest.run(conn, actor(staff), max(1, min(body.limit, 5000)))
    except (OSError, ValueError, PermissionError) as e:
        raise HTTPException(400, f"导入失败：{type(e).__name__}")
    _audit(staff, "只读导入论坛数据", res)
    return res


@router.get("/data/batches")
def data_batches(staff: dict = Depends(perm("data.read"))):
    return {"batches": ingest.batches(), "imports": sorted(p.name for p in ingest.imports_dir().glob("*.jsonl"))}


@router.get("/data/records")
def data_records(status: str = "", staff: dict = Depends(perm("data.records"))):
    return {"records": ingest.records(status, 200)}


@router.get("/data/records/{rid}")
def data_record(rid: int, staff: dict = Depends(perm("label.evidence"))):
    with db.transaction():
        rec = sample_labels.labelable(rid)
        if not rec:
            raise HTTPException(404, "没有可访问的标注样本")
        st = sample_labels.state(rid)
        voted = any(x["labeler"] == actor(staff) for x in st["labels"])
        can_label = not voted and st["status"] in ("unlabeled", "single")
        can_arbitrate = st["status"] == "disputed" and not voted and rbac.can(staff["role"], "label.arbitrate")
        if not (can_label or can_arbitrate or staff["role"] == "admin"):
            raise HTTPException(404, "没有可访问的标注样本")
        _audit(staff, "读取导入样本", {"record": rid})
        votes = [x["label"] for x in st["labels"] if x["round"] == "first"] if can_arbitrate else []
        return {**rec, "label_status": st["status"], "can_label": can_label, "can_arbitrate": can_arbitrate, "votes": votes,
                "options": list(sample_labels.labels.LABELS)}


@router.get("/data/label-queue")
def data_label_queue(kind: str = "need_first", staff: dict = Depends(perm("label.read"))):
    if kind == "disputed" and not rbac.can(staff["role"], "label.arbitrate"):
        raise HTTPException(403, "待仲裁队列仅向仲裁员开放")
    items = _400(sample_labels.queue, kind, 50, actor(staff))
    return {"items": [{k: x[k] for k in ("id", "scene", "target_type", "reported_at", "label_status")} for x in items],
            "agreement": sample_labels.agreement()}


class SampleLabelIn(BaseModel):
    label: str
    scene: str = ""
    rule_id: str = ""
    note: str = ""


@router.post("/data/records/{rid}/labels")
def data_label(rid: int, body: SampleLabelIn, staff: dict = Depends(perm("label.first"))):
    st = _400(sample_labels.add, rid, body.label, actor(staff), body.scene, body.rule_id, body.note)
    _audit(staff, "标注导入样本", {"record": rid, "label": body.label})
    return {"status": st["status"]}


@router.post("/data/records/{rid}/arbitrate")
def data_arbitrate(rid: int, body: SampleLabelIn, staff: dict = Depends(perm("label.arbitrate"))):
    st = _400(sample_labels.add, rid, body.label, actor(staff), body.scene, body.rule_id, body.note, arbitration=True)
    _audit(staff, "仲裁导入样本", {"record": rid, "label": body.label})
    return {"status": st["status"]}


@router.get("/data/quality")
def data_quality(data_source: str = "", dataset_id: Optional[int] = None, staff: dict = Depends(perm("label.quality"))):
    return _400(quality.report, data_source, dataset_id)


# ---------------- 数据集 ----------------
class DatasetIn(BaseModel):
    name: str
    data_source: str = "real"
    scenes: List[str] = []
    oot_ratio: float = 0.2
    holdout_ratio: float = 0.2


@router.get("/datasets")
def dataset_list(staff: dict = Depends(perm("dataset.read"))):
    return {"datasets": datasets.listing()}


@router.get("/datasets/{did}")
def dataset_get(did: int, staff: dict = Depends(perm("dataset.read"))):
    d = datasets.get(did)
    if not d:
        raise HTTPException(404, "数据集不存在")
    return {**d, "verify": datasets.verify(did), "evaluations": evaluation.listing(did)}


@router.post("/datasets")
def dataset_create(body: DatasetIn, staff: dict = Depends(perm("dataset.manage"))):
    d = _400(datasets.create, body.name, body.data_source, actor(staff), body.scenes or None, body.oot_ratio, body.holdout_ratio)
    _audit(staff, "生成数据集", {"id": d["id"], "name": d["name"], "version": d["version"], "stats": d["stats"]})
    return d


@router.post("/datasets/{did}/freeze")
def dataset_freeze(did: int, staff: dict = Depends(perm("dataset.manage"))):
    d = _400(datasets.freeze, did, actor(staff))
    _audit(staff, "冻结数据集", {"id": did, "sha256": d["sha256"]})
    return d


@router.post("/datasets/{did}/export")
def dataset_export(did: int, staff: dict = Depends(perm("dataset.manage"))):
    res = _400(datasets.export, did)
    _audit(staff, "导出数据集", {"id": did, "sha256": res["sha256"]})
    return {k: v for k, v in res.items() if k != "dir"}


# ---------------- 评测 ----------------
class EvalIn(BaseModel):
    dataset_id: int
    scorer: str = "content_lr"
    baseline_eval_id: Optional[int] = None
    golden_id: int | None = None   # V2 No.014：额外在黄金集上评测（黄金集不参与训练）


@router.get("/evaluations")
def eval_list(staff: dict = Depends(perm("eval.read"))):
    return {"evaluations": evaluation.listing(), "scorers": evaluation.available(), "gates": evaluation.DEFAULT_GATES}


@router.post("/evaluations")
def eval_run(body: EvalIn, staff: dict = Depends(perm("eval.run"))):
    e = _400(evaluation.evaluate, body.dataset_id, body.scorer, actor(staff), body.baseline_eval_id, None, body.golden_id)
    e.pop("_model", None)
    _audit(staff, "离线评测", {"id": e["id"], "dataset": body.dataset_id, "scorer": body.scorer, "passed": e["passed"]})
    return e


class CompareIn(BaseModel):
    a: int
    b: int


@router.post("/evaluations/compare")
def eval_compare(body: CompareIn, staff: dict = Depends(perm("eval.read"))):
    return _400(evaluation.compare, body.a, body.b)
