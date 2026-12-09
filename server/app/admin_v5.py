"""V2 Batch 5 后台接口：训练任务（No.007）、知识库治理（No.008）、大模型治理（No.009）。

模型、知识库检索配置、大模型登记、Prompt、分级调度策略的版本创建 / 审批 / 发布都走
/admin/api/governance/*（统一生命周期，见 admin_v3）。这里只提供训练任务、评测与统计。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import config, evaluation, kbgov, llmgov, training, vectors
from .auth_deps import actor, perm

router = APIRouter(prefix="/admin/api")


class TrainIn(BaseModel):
    algo: str
    dataset_id: int
    baseline_eval_id: int | None = None
    gates: dict | None = None
    note: str = ""


class KbEvalIn(BaseModel):
    config: dict | None = None
    k: int = 5
    include_synthetic: bool = False
    kbs: list[str] = ["violation", "normal"]


@router.get("/training/jobs")
def training_jobs(staff: dict = Depends(perm("model.read"))):
    return {"jobs": training.listing(), "algos": training.ALGOS, "available": sorted(evaluation.available())}


@router.post("/training/jobs")
def training_submit(body: TrainIn, staff: dict = Depends(perm("model.train"))):
    try:
        return training.submit(body.algo, body.dataset_id, actor(staff), body.baseline_eval_id, body.gates, body.note)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/training/jobs/{jid}")
def training_job(jid: int, staff: dict = Depends(perm("model.read"))):
    j = training.get(jid)
    if not j:
        raise HTTPException(404, "训练任务不存在")
    return j


@router.get("/kb/overview")
def kb_overview(staff: dict = Depends(perm("kb.read"))):
    return {"kbs": kbgov.overview(), "defaults": kbgov.DEFAULTS, "modes": kbgov.MODES,
            "note": "检索结果只作信号（相似 ≠ 事实）；后台新增条目须由另一人审核生效"}


@router.get("/kb/evals")
def kb_evals(staff: dict = Depends(perm("kb.read"))):
    return {"evals": kbgov.evals()}


@router.post("/kb/eval")
def kb_eval(body: KbEvalIn, staff: dict = Depends(perm("kb.edit"))):
    bad = set(body.kbs) - set(vectors.KBS)
    if bad or not body.kbs:
        raise HTTPException(400, "知识库名称不正确")
    if not 1 <= body.k <= 20:
        raise HTTPException(400, "k 须为 1–20")
    try:
        if body.config:
            kbgov.validate(body.config)
        return kbgov.retrieval_eval(body.config, body.k, actor(staff), body.include_synthetic, tuple(body.kbs))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _prompt_info() -> dict:
    tpl, ver, status = llmgov.prompt_for("investigate.system")
    return {"custom": tpl is not None, "version": ver, "status": status}


@router.get("/agent-b/shadow")
def agent_b_shadow(days: int = 30, limit: int = 100, staff: dict = Depends(perm("llm.costs.read"))):
    """B 调查 Agent 影子运行：和 A 的意见对比（只记录，不影响案件）。"""
    from . import agent_b
    return {"stats": agent_b.stats(max(1, min(days, 365))), "items": agent_b.recent(limit)}


@router.get("/agent-b/shadow/{bid}")
def agent_b_shadow_detail(bid: int, staff: dict = Depends(perm("llm.costs.read"))):
    from . import agent_b
    row = agent_b.detail(bid)
    if not row:
        raise HTTPException(404)
    return row


@router.get("/llm/governance")
def llm_governance(days: int = 30, staff: dict = Depends(perm("llm.costs.read"))):
    days = max(1, min(days, 365))
    return {"allowed_models": sorted(allowed for allowed in llmgov.allowed_models() if allowed),
            "default_model": config.LLM_MODEL,
            "layers": {k: llmgov.model_for(k) for k in ("tier2", "tier3", "chat")},
            "prompt": _prompt_info(),
            "dispatch": llmgov.policy(),
            "model_stats": llmgov.model_stats(days), "dispatch_stats": llmgov.dispatch_stats(days),
            "note": "大模型和 Agent 只读，不能处罚；不调用大模型的调度层一律转人工。费用为按登记单价的估算。"}
