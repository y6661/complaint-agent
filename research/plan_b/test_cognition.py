import unittest
from time import monotonic
from unittest.mock import patch

from .adaptive import Limits
from .cognition import CognitivePolicy, investigate_cognitively
from .cognitive_tools import Tool, ToolGrant, replay_observation
from .cognitive_evaluate import evaluate, observation_planner
from .cognitive_world import DEVELOPMENT, FINAL, world
from .evaluate import synthetic_case


def tool(name, value, *, strength=0, probe=False, cost=1, parameters=(), family=None):
    reader = value if callable(value) else lambda _scope, _params: value
    return Tool(name, "laboratory", "v1", f"Read {name} independently", parameters, reader,
                strength=strength, cost=cost, probe=() if probe else None, family=family or name)


def hypothesis(context, variable, *, entity="entry", covers=(), members=(), source="traffic"):
    return {"action": "hypothesis", "mechanism": f"Test whether {variable} changes the observed {source}",
            "entities": [entity], "variables": [variable, source],
            "links": [[variable, "changes", source]], "covers": list(covers), "members": list(members),
            "cites": [key for key, entry in context["evidence"].items() if entry["status"] == "observed"][-2:]}


def task(name, *checks, **arguments):
    return {"action": "task", "tool": name, "arguments": arguments, "checks": [
        {"hypothesis": key, "signal": signal, "op": "eq", "expected": expected, "explains": list(explains)}
        for key, signal, expected, *explains in checks]}


def frame(context, evidence_name, *, metric=None, focus=()):
    refs = [ref for ref, data in context["evidence"].items() if data["tool"] == evidence_name]
    return {"action": "reframe", "question": "Explain the observations under the corrected scope",
            "metric": metric or context["question"]["metric"], "focus": list(focus),
            "reason": f"New observations from {evidence_name} distinguish the original problem", "cites": refs}


def packet(*actions):
    return {"actions": list(actions)}


STOP = {"action": "stop"}


class CognitionTests(unittest.TestCase):
    def investigate(self, tools, planner, *, rows=False, allow=None, limits=Limits(replay_rounds=12),
                    policy=CognitivePolicy()):
        case = synthetic_case("unknown", 31)
        if rows:
            case.payload["event"]["current"] += 2000
        else:
            case.payload["event"]["baseline"] = None
            case.payload["event"]["current"] = None
            for cohort in case.payload["cohorts"]:
                case.payload["cohorts"][cohort].clear()
        grant = ToolGrant(case.scope, frozenset(
            (spec.source, spec.name) for spec in tools if allow is None or spec.name in allow))
        return investigate_cognitively(case.payload, grant, planner, tools=tools, limits=limits, policy=policy)

    def test_all_wrong_and_anchored_hypotheses_escape_via_independent_probe(self):
        staged = [
            tool("entry", {"phenomena": {"spike": True}}, probe=True),
            tool("external_probe", {"phenomena": {"queue_gap": True}}, probe=True),
            tool("initial_check", {"signals": {"shift": False}}, strength=2),
            tool("queue_audit", {"signals": {"delay": True}}, strength=2),
        ]
        observed = []
        def planner(context):
            observed.append(context)
            if not context["hypotheses"]:
                self.assertNotIn("queue_gap", context["phenomena"])
                return packet(hypothesis(context, "ad_signal", entity="surface_a", covers=("spike",)),
                              hypothesis(context, "ad_signal", entity="surface_b", covers=("spike",)),
                              task("initial_check", ("H1", "shift", True), ("H2", "shift", True)))
            if "queue_gap" not in context["phenomena"]:
                return packet()
            if len(context["hypotheses"]) == 2:
                self.assertEqual({item["status"] for item in context["hypotheses"]}, {"contradicted"})
                return packet(hypothesis(context, "queue_latency", covers=("queue_gap",)),
                              task("queue_audit", ("H3", "delay", True, "queue_gap")))
            return packet(STOP)

        report = self.investigate(staged, planner)
        self.assertEqual([item["status"] for item in report["hypotheses"]],
                         ["contradicted", "contradicted", "supported"])
        self.assertIn("spike", report["unexplained"])
        self.assertIn("limited_mechanism_diversity", {item["reason"] for item in report["failures"]})
        opens = [step["tool"] for step in report["trace"] if step.get("lane") == "independent_open_observation"]
        self.assertIn("external_probe", opens)
        self.assertGreaterEqual(len(observed), 3)

    def test_revises_wrong_metric_then_redefines_problem_from_second_observation(self):
        staged = [
            tool("audit_denominator", {"phenomena": {"repeat_records": 30}}, probe=True),
            tool("detail", {"phenomena": {"shifted_window": 19}}),
            tool("expensive", {"signals": {"cause": True}}, strength=1, cost=20),
            tool("test_window", {"signals": {"alignment": True}}, strength=2),
        ]
        def planner(context):
            now = context["question"]["id"]
            if now == "P0" and not context["hypotheses"]:
                return packet(hypothesis(context, "new_users", covers=("declared_change",)),
                              task("detail"), task("expensive", ("H1", "cause", True)))
            if now == "P0":
                return packet(frame(context, "audit_denominator", metric="unique_entity_count",
                                    focus=("repeat_records",)))
            if now == "P1":
                return packet(frame(context, "detail", focus=("shifted_window",)))
            if len(context["hypotheses"]) == 1:
                return packet(hypothesis(context, "window_alignment", covers=("shifted_window",)),
                              task("test_window", ("H2", "alignment", True, "shifted_window")))
            return packet(STOP)

        report = self.investigate(staged, planner, rows=True, policy=CognitivePolicy(open_probes=1))
        self.assertEqual(report["alert_status"], "mismatch")
        self.assertEqual([item["metric"] for item in report["problem_revisions"]],
                         ["record_count", "unique_entity_count", "unique_entity_count"])
        self.assertEqual(report["problem_revisions"][2]["focus"], ("shifted_window",))
        self.assertEqual(report["problem_revisions"][2]["parent"], "P1")
        self.assertEqual(report["hypotheses"][0]["revision"], "P0")
        self.assertEqual(report["hypotheses"][1]["revision"], "P2")
        self.assertEqual(report["original_alert"]["current"], 2240)
        self.assertNotIn("shifted_window", report["unexplained"])
        self.assertIn("repeat_records", report["unexplained"])
        self.assertTrue(any(item["state"] == "superseded" for item in report["tasks"]))
        self.assertFalse(any(item.get("tool") == "expensive" for item in report["trace"]))

    def test_combination_requires_support_for_its_members_and_joint_test(self):
        staged = [
            tool("survey", {"phenomena": {"duplication": True, "visibility": True}}, probe=True),
            tool("components", {"signals": {"duplicate": True, "visible": True}}, strength=2),
            tool("joint_sample", {"signals": {"joint": True}}, strength=2),
        ]
        def planner(context):
            hypotheses = context["hypotheses"]
            if not hypotheses:
                return packet(hypothesis(context, "retry", covers=("duplication",)),
                              hypothesis(context, "placement", covers=("visibility",)),
                              task("components", ("H1", "duplicate", True, "duplication"),
                                   ("H2", "visible", True, "visibility")))
            if len(hypotheses) == 2:
                return packet(hypothesis(context, "combined_interaction", members=("H1", "H2"),
                                         covers=("duplication", "visibility")),
                              task("joint_sample", ("H3", "joint", True, "duplication", "visibility")))
            return packet(STOP)

        report = self.investigate(staged, planner)
        self.assertEqual([item["status"] for item in report["hypotheses"]], ["supported"] * 3)
        self.assertEqual(report["hypotheses"][2]["members"], ("H1", "H2"))
        self.assertFalse(report["unexplained"])
        self.assertEqual(report["root_cause_status"], "UNKNOWN")

    def test_new_observation_changes_next_tool_within_authorized_parameters(self):
        def run(surface):
            staged = [tool("survey", {"signals": {"focus": surface}}, probe=True),
                      tool("inspect", lambda _scope, params: {"signals": {"enabled": params["surface"] == surface}},
                           parameters=(("surface", ("left", "right")),), strength=2)]
            def planner(context):
                if not context["hypotheses"]:
                    value = next(row["signals"]["focus"] for row in context["evidence"].values()
                                 if row["tool"] == "survey")
                    return packet(hypothesis(context, "placement"),
                                  task("inspect", ("H1", "enabled", True), surface=value))
                return packet(STOP)
            return self.investigate(staged, planner)
        for surface in ("left", "right"):
            report = run(surface)
            self.assertEqual(report["hypotheses"][0]["status"], "supported")
            self.assertEqual(dict(report["tasks"][0]["arguments"])["surface"], surface)

    def test_stronger_evidence_reverses_support(self):
        staged = [tool("indicator", {"signals": {"delay": True}}, strength=1),
                  tool("independent_review", {"signals": {"delay": False}}, strength=2)]
        def planner(context):
            if not context["hypotheses"]:
                return packet(hypothesis(context, "delay"), task("indicator", ("H1", "delay", True)))
            current = context["hypotheses"][0]
            if current["status"] == "supported":
                return packet(task("independent_review", ("H1", "delay", True)))
            return packet(STOP)
        report = self.investigate(staged, planner)
        self.assertEqual(report["hypotheses"][0]["status"], "contradicted")
        self.assertTrue(report["hypotheses"][0]["support"])
        self.assertTrue(report["hypotheses"][0]["counter_evidence"])
        self.assertIn("evidence_conflict", {row["reason"] for row in report["failures"]})
        self.assertEqual(report["status"], "UNKNOWN")

    def test_bounds_and_missing_tool_never_create_support(self):
        calls = []
        def unreachable(scope, args):
            calls.append((scope, args))
            return {"signals": {"answer": True}}
        staged = [tool("private", unreachable, probe=True), tool("empty", {"signals": {"answer": None}}, strength=2),
                  tool("expensive", unreachable, strength=2, cost=25,
                       parameters=(("surface", ("authorized",)),))]
        def planner(context):
            if not context["hypotheses"]:
                self.assertNotIn("private", {item["name"] for item in context["tools"]})
                return packet(hypothesis(context, "cause"),
                              task("private", ("H1", "answer", True)),
                              task("expensive", ("H1", "answer", True), surface="private"),
                              task("expensive", ("H1", "answer", True), surface="authorized"),
                              task("empty", ("H1", "answer", True)))
            return packet(STOP)
        report = self.investigate(staged, planner, allow={"empty", "expensive"}, policy=CognitivePolicy(credits=3))
        self.assertEqual(calls, [])
        self.assertEqual([row["reason"] for row in report["rejections"]], ["authorization_denied"] * 2)
        self.assertEqual(report["hypotheses"][0]["status"], "insufficient")
        self.assertEqual(report["status"], "UNKNOWN")
        self.assertLessEqual(report["usage"]["tool_credits"], 3)
        self.assertTrue(report["human_review_required"])
        self.assertFalse(report["external_write"] or report["auto_punish"])

    def test_fake_revision_and_shallow_rewording_do_not_restart(self):
        staged = [tool("survey", {"phenomena": {"new_topic": 1}}, probe=True)]
        def planner(context):
            if context["rejections"]:
                return packet(STOP)
            valid = frame(context, "survey", focus=("new_topic",))
            return packet(dict(valid, cites=["invented"]), dict(valid, focus=[]), valid)
        report = self.investigate(staged, planner)
        self.assertEqual(len(report["problem_revisions"]), 2)
        self.assertEqual(len(report["rejections"]), 2)


    def test_scheduler_prioritizes_discriminating_evidence_and_respects_credit_ceiling(self):
        calls = []
        def reader(name, value):
            def read(_scope, _args):
                calls.append(name)
                return {"signals": {"present": value}}
            return read
        staged = [tool("slow", reader("slow", True), strength=2, cost=4),
                  tool("separating", reader("separating", True), strength=2, cost=2)]
        def planner(context):
            if not context["hypotheses"]:
                return packet(hypothesis(context, "first"), hypothesis(context, "rival"),
                              task("slow", ("H1", "present", True)),
                              task("separating", ("H1", "present", True), ("H2", "present", False)))
            return packet(STOP)
        result = self.investigate(staged, planner, policy=CognitivePolicy(credits=2, open_probes=0))
        self.assertEqual(calls, ["separating"])
        self.assertEqual(result["stop_reason"], "tool_credit_budget")
        self.assertEqual([item["status"] for item in result["hypotheses"]], ["supported", "contradicted"])

    def test_no_replacement_evidence_stops_unknown(self):
        staged = [tool("only_available", {"signals": {"present": False}}, strength=2)]
        def planner(context):
            if not context["hypotheses"]:
                return packet(hypothesis(context, "only_candidate"), task("only_available", ("H1", "present", True)))
            return packet({"action":"request","need":"Retrospective data are missing","cites":list(context["evidence"])})
        result = self.investigate(staged, planner)
        self.assertEqual(result["stop_reason"], "additional_evidence_required")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["hypotheses"][0]["status"], "contradicted")

    def test_supported_hypothesis_prompts_a_bounded_alternative_review(self):
        staged = [tool("first_test", {"signals": {"marker": True}}, strength=2),
                  tool("alternate_test", {"signals": {"marker": False}}, strength=2)]
        stops = []
        def planner(context):
            if not context["hypotheses"]:
                return packet(hypothesis(context, "initial"), task("first_test", ("H1", "marker", True)))
            if len(context["hypotheses"]) == 1 and not stops:
                stops.append(True)
                return packet(STOP)
            if len(context["hypotheses"]) == 1:
                self.assertIn("alternative_explanations_unchecked", context["failure_signals"])
                return packet(hypothesis(context, "alternative"), task("alternate_test", ("H2", "marker", True)))
            return packet(STOP)
        result = self.investigate(staged, planner)
        self.assertTrue(any(step["action"] == "review_alternatives" for step in result["trace"]))
        self.assertEqual([item["status"] for item in result["hypotheses"]], ["supported", "contradicted"])

    def test_late_reader_result_is_not_used_as_evidence(self):
        expired = False
        def fake_clock():
            return 10**15 if expired else monotonic()
        def reader(_scope, _params):
            nonlocal expired
            expired = True
            return {"signals": {"late": True}}
        staged = [tool("late", reader, strength=2)]
        def planner(context):
            return packet(hypothesis(context, "effect"), task("late", ("H1", "late", True)))
        with patch("research.plan_b.adaptive.monotonic", fake_clock), patch(
                "research.plan_b.cognition.monotonic", fake_clock):
            result = self.investigate(staged, planner)
        self.assertEqual(result["stop_reason"], "time_budget")
        self.assertFalse(result["evidence"])
        self.assertEqual(result["status"], "UNKNOWN")

    def test_frozen_cases_withhold_labels_and_replay_evidence(self):
        self.assertFalse({seed for seed, _ in DEVELOPMENT} & {seed for seed, _ in FINAL})
        new_world = world(88103, "compound")
        received = []
        def planner(context):
            self.assertFalse({"truth_variables", "truth_focus", "ground_truth"} & set(context))
            received.append(context)
            return observation_planner(context)
        limits = Limits(operations=36, replay_rounds=14)
        result = investigate_cognitively(new_world.payload, new_world.grant, planner, tools=new_world.tools,
                                         limits=limits)
        self.assertGreater(len(received), 1)
        nodes = {row["variables"][0] for row in result["hypotheses"] if row["status"] == "supported"}
        self.assertEqual(nodes, new_world.truth_variables)
        reference, observation = next((ref, row) for ref, row in result["evidence"].items()
                                      if row["kind"] == "cognitive_observation")
        self.assertTrue(replay_observation(new_world.payload, new_world.grant, new_world.tools, limits,
                                           reference, observation))
        self.assertFalse(replay_observation(new_world.payload, new_world.grant, new_world.tools, limits,
                                            reference, dict(observation, strength=2)))

    def test_ablation_is_labelled_and_uses_same_cost_ceiling(self):
        report = evaluate()
        self.assertEqual(report["real_model_comparison"], "not_run")
        self.assertEqual(report["plan_a_replay"], "not_run")
        self.assertEqual(report["arms"]["full"]["problem_reframe"], [2, 2])
        self.assertEqual(report["arms"]["without_problem_revision"]["problem_reframe"], [0, 2])
        self.assertEqual(report["arms"]["full"]["definite_attributions"], 0)
        for arm in report["arms"].values():
            self.assertTrue(all(row["cost"] <= 30 for row in arm["samples"]))


if __name__ == "__main__":
    unittest.main()
