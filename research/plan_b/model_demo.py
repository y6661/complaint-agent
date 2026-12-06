"""Recorded planner turns for a demo of evidence-driven hypothesis revision."""
from .adaptive import Limits
from .evaluate import synthetic_case
from .reasoning import investigate_with_model


def demo():
    case = synthetic_case("category", 91)
    case.payload["event"]["claim"] = "举报称变化可能来自原有 app 渠道。该主张待核对。"

    def planner(context):
        history = context["model_hypotheses"]
        refs = list(context["evidence"])
        if not history:
            mechanism, prediction, parent = "若原有 app 渠道带来变化，app 占比应上升。", "increase", None
        elif len(history) == 1 and history[0]["status"] == "contradicted":
            mechanism, prediction, parent = "考虑渠道迁移。app 占比应下降，后续需核对 web 入口。", "decrease", history[0]["id"]
        else:
            return {"action": "request_evidence", "need": "需要版本发布和曝光数据区分渠道迁移与真实风险上升。",
                    "cites": refs[-1:]}
        return {"action": "hypothesis", "mechanism": mechanism, "cites": refs[-1:], "revises": parent,
                "test": {"operator": "category", "fields": ["channel"], "label": ["app"], "prediction": prediction}}

    result = investigate_with_model(case.payload, case.scope, planner, limits=Limits(seconds=5))
    result["planner_source"] = "scripted_replay"
    return result
