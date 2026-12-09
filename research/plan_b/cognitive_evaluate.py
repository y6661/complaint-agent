"""Offline ablations with the same feedback-dependent simulator and fixed limits."""
import json
from statistics import mean, median

from .adaptive import Limits
from .cognition import CognitivePolicy, investigate_cognitively
from .cognitive_world import FINAL, world
from .contracts import digest

POLICIES = {
    "full": CognitivePolicy(credits=30, open_probes=3),
    "without_independent_scan": CognitivePolicy(credits=30, open_probes=0),
    "without_problem_revision": CognitivePolicy(credits=30, open_probes=3, allow_reframe=False),
    "without_both": CognitivePolicy(credits=30, open_probes=0, allow_reframe=False),
}
LIMITS = Limits(operations=36, replay_rounds=14)


def observation_planner(context):
    """A deterministic simulator, without seed, ground truth, case labels or concealed state."""
    evidence = context["evidence"]
    survey = [(ref, entry) for ref, entry in evidence.items() if entry["tool"] == "cross_section"]
    question = context["question"]
    active = [item for item in context["hypotheses"] if item["revision"] == question["id"]]
    refs = [ref for ref, item in evidence.items() if item["status"] == "observed"]
    if not active and question["id"] == "P0":
        return {"actions": [
            {"action": "hypothesis", "mechanism": "The original intake level may have increased",
             "entities": ["stream"], "variables": ["volume", "reports"], "links": [["volume", "raises", "reports"]],
             "covers": [], "cites": refs[-1:], "members": []},
            {"action": "task", "tool": "check_original", "arguments": {},
             "checks": [{"hypothesis": f"H{len(context['hypotheses']) + 1}", "signal": "increase_exposure",
                         "op": "eq", "expected": True, "explains": []}]},
        ]}
    if not survey:
        return {"actions": [{"action": "stop"}]}
    if any(task["state"] == "pending" for task in context["pending"]):
        return {"actions": []}
    survey_ref, clues = survey[-1]
    focus = sorted(clues["phenomena"])
    if (question["id"] == "P0" and context["alert_status"] == "mismatch"
            and not context["rejections"]):
        return {"actions": [{"action": "reframe", "question": "Explain the localized shift using entity counts",
                             "metric": "unique_entity_count", "focus": focus,
                             "reason": "Recomputed alert disagrees with declared volume and the scout found local effects",
                             "cites": refs[-4:]}]}
    seen = {variable for item in active for variable in item["variables"]}
    options = sorted((key for key in clues["signals"] if key not in seen),
                     key=lambda key: (-clues["signals"][key], key))
    if not options:
        return {"actions": [{"action": "stop"}]}
    node = options[0]
    identifier = f"H{len(context['hypotheses']) + 1}"
    return {"actions": [
        {"action": "hypothesis", "mechanism": f"Localized change at {node} contributes to the shift",
         "entities": ["stream"], "variables": [node, "reports"], "links": [[node, "changes", "reports"]],
         "covers": focus, "cites": [survey_ref], "members": []},
        {"action": "task", "tool": "replicated_check", "arguments": {"node": node},
         "checks": [{"hypothesis": identifier, "signal": "change", "op": "ge", "expected": 12, "explains": focus}]},
    ]}


def evaluate():
    arms = {}
    for name, policy in POLICIES.items():
        samples = []
        for seed, kind in FINAL:
            case = world(seed, kind)
            report = investigate_cognitively(case.payload, case.grant, observation_planner, tools=case.tools,
                                             limits=LIMITS, policy=policy)
            revision = report["problem_revisions"][-1]
            active = [item for item in report["hypotheses"] if item["revision"] == revision["id"]]
            nodes = {item["variables"][0] for item in active if item["status"] == "supported"
                     and item["variables"][0].startswith("node")}
            proposed = {item["variables"][0] for item in active if item["variables"][0].startswith("node")}
            predicted_links = {tuple(link) for item in active if item["status"] == "supported"
                               for link in item["links"]}
            truth_links = {(key, "changes", "reports") for key in case.truth_variables}
            samples.append({
                "seed": seed, "truth": sorted(case.truth_variables), "supported_nodes": sorted(nodes),
                "correct_variables": len(nodes & case.truth_variables), "variables": len(case.truth_variables),
                "supported_mechanisms": len(truth_links & predicted_links), "mechanisms": len(truth_links),
                "false_supported_nodes": len(nodes - case.truth_variables),
                "multi_case": len(truth_links) > 1, "collapsed": 0 < len(proposed & case.truth_variables) < 2,
                "no_candidate": not proposed, "wrong_frame": case.incorrect_frame,
                "correct_reframe": (case.incorrect_frame and revision["metric"] == "unique_entity_count"
                                    and set(revision["focus"]) == case.truth_focus),
                "needs_abstention": case.cannot_resolve, "unknown": report["status"] == "UNKNOWN",
                "definite_attribution": report["root_cause_status"] != "UNKNOWN",
                "cost": report["usage"]["tool_credits"], "rounds": report["usage"].get("proposal", 0),
                "stop": report["stop_reason"],
            })
        multi = [row for row in samples if row["multi_case"]]
        reframe = [row for row in samples if row["wrong_frame"]]
        abstention = [row for row in samples if row["needs_abstention"]]
        definite = [row for row in samples if row["definite_attribution"]]
        arms[name] = {
            "unknown_variables": [sum(row["correct_variables"] for row in samples),
                                  sum(row["variables"] for row in samples)],
            "mechanism_coverage": [sum(row["supported_mechanisms"] for row in samples),
                                   sum(row["mechanisms"] for row in samples)],
            "collapse": [sum(row["collapsed"] for row in multi), len(multi)],
            "multi_cases_without_candidates": sum(row["no_candidate"] for row in multi),
            "problem_reframe": [sum(row["correct_reframe"] for row in reframe), len(reframe)],
            "correct_abstention": [sum(row["unknown"] for row in abstention), len(abstention)],
            "definite_attributions": len(definite), "erroneous_attribution_rate": None,
            "false_supported_nodes": sum(row["false_supported_nodes"] for row in samples),
            "mean_credits": mean(row["cost"] for row in samples),
            "median_rounds": median(row["rounds"] for row in samples), "samples": samples,
        }
    return {"kind": "synthetic_behavioral_ablation", "manifest_hash": digest(FINAL),
            "frozen_cases": len(FINAL), "limits": LIMITS.__dict__,
            "planner": "feedback-dependent simulator with scoring labels withheld",
            "real_model_comparison": "not_run", "plan_a_replay": "not_run", "arms": arms}


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
