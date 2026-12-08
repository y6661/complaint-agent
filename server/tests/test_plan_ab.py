"""Combined edition tests using only generated platform records."""
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

_DATA = tempfile.TemporaryDirectory(prefix="complaint-ab-tests-")
os.environ.update(DATA_DIR=_DATA.name, APP_ENV="test", ADMIN_TOKEN="plan-ab-test-admin",
                  DEMO_MODE="0", WX_APPID="", WX_SECRET="", LLM_API_KEY="", SCHEDULER_ENABLED="0",
                  STAFF_TOKENS="op:reviewer:plan-ab-test-operator")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
app = importlib.import_module("server.app.main").app
db = importlib.import_module("server.app.db")
rules = importlib.import_module("server.app.rules")
events_api = importlib.import_module("server.app.events_api")
platforms = importlib.import_module("server.app.platforms")
plan_ab = importlib.import_module("server.app.plan_ab")

NOW = {"metric": "record_count", "baseline": 192, "current": 192,
       "before": ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
       "after": ["2026-01-02 00:00:00", "2026-01-03 00:00:00"]}


class PlanABTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        for pid in ("alpha", "bravo", "empty"):
            platforms.create(pid, pid, "test")
        with db.transaction():
            for pid in ("alpha", "bravo"):
                for day, scenario in (("01", "spam"), ("02", "fraud")):
                    for i in range(192 if pid == "alpha" else 5):
                        db.x("""INSERT INTO cases(platform_id,kind,reporter,target_kind,scenario,created_at,reason,status)
                                VALUES(?,'report',?,'content',?,?,?,'dismissed')""",
                             (pid, f"private-account-{i}", scenario,
                              f"2026-01-{day} 09:12:00", "untrusted-private-text"))

    def setUp(self):
        Path(_DATA.name, "plan-ab.json").write_text('{"enabled_platforms":["alpha","empty"]}')

    def send(self, event, pid="alpha", kind="risk.anomaly", data=None, signer=None):
        encoded = json.dumps({"event_id": event, "type": kind, "data": NOW if data is None else data}).encode()
        timestamp = str(int(time.time()))
        path = "/v1/events"
        signature = events_api.sign(platforms.secret(signer or pid, "events"), timestamp, "POST", path, encoded)
        return self.client.post(path, content=encoded, headers={
            "X-CA-Platform": pid, "X-CA-Timestamp": timestamp, "X-CA-Signature": signature})

    def aggregate_policy(self, *, model=False):
        Path(_DATA.name, "plan-ab.json").write_text(json.dumps({
            "enabled_platforms": ["alpha"], "aggregate_platforms": ["alpha"],
            "model_platforms": ["alpha"] if model else [],
        }))

    def review_client(self):
        admin, operator = TestClient(app), TestClient(app)
        self.assertEqual(admin.post("/admin/api/login", json={"password": "plan-ab-test-admin"}).status_code, 200)
        self.assertEqual(operator.post("/admin/api/login", json={"password": "plan-ab-test-operator"}).status_code, 200)
        self.assertEqual(admin.put("/admin/api/scopes/op", json={"spec": {"platforms": ["alpha"]}}).status_code, 200)
        return operator

    def observations(self):
        return {
            "before": {"comments": {"exposures": 9000, "reports": 144},
                       "private_messages": {"exposures": 3000, "reports": 48},
                       "other": {"exposures": 0, "reports": 0}},
            "after": {"comments": {"exposures": 9000, "reports": 48},
                      "private_messages": {"exposures": 3000, "reports": 144},
                      "other": {"exposures": 0, "reports": 0}},
        }

    def test_signed_aggregate_opt_in_and_inconsistent_source(self):
        packet = {**NOW, "observations": self.observations()}
        self.assertEqual(self.send("disabled-aggregates", data=packet).status_code, 403)
        self.aggregate_policy()
        self.assertEqual(self.send("extra-data", data={**NOW, "observations": {"private_text": "refused"}}).status_code, 400)
        packet["observations"]["after"]["comments"]["reports"] += 1
        receipt = self.send("inconsistent-aggregates", data=packet)
        self.assertEqual(receipt.status_code, 200, receipt.text)
        no = receipt.json()["risk_event_no"]
        result = self.review_client().get(f"/admin/api/plan-ab/reviews/{no}?platform=alpha").json()["evidence"]
        comparison = result["cross_source"]
        self.assertFalse(comparison["report_totals_match"])
        self.assertIsNone(comparison["channels"]["comments"]["after"]["reports_per_1000_exposures"])
        self.assertIn("reconciled_channel_report_totals", comparison["missing"])

    def test_cross_source_followup_updates_same_risk_event_and_retains_history(self):
        self.aggregate_policy(model=True)
        contexts = []

        def planner(context):
            contexts.append(context)
            if "previous_review" not in context:
                return {"actions": [{"action": "request", "need": "Compare exposure across channels", "cites": []}]}
            return {"actions": [{"action": "stop"}]}

        with patch.object(plan_ab, "_model_planner", return_value=planner):
            receipt = self.send("supplement-original", data={**NOW, "current": 576})
            self.assertEqual(receipt.status_code, 200, receipt.text)
            no = receipt.json()["risk_event_no"]
            operator = self.review_client()
            url = f"/admin/api/plan-ab/reviews/{no}"
            initial = operator.get(url + "?platform=alpha").json()
            self.assertTrue(initial["can_supplement"])
            self.assertIn("channel_reports_and_exposures", initial["evidence"]["cross_source"]["missing"])
            endpoint = url + "/supplements?platform=alpha"
            body = {"expected_revision": 0, "observations": self.observations()}
            result = operator.post(endpoint, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json(), {"revision": 1, "idempotent": False})
            context_count = len(contexts)
            self.assertTrue(operator.post(endpoint, json=body).json()["idempotent"])
            self.assertEqual(len(contexts), context_count)
            body["observations"]["after"]["other"]["exposures"] = 1
            self.assertEqual(operator.post(endpoint, json=body).status_code, 409)
            wrong_tenant = operator.post(url + "/supplements?platform=bravo", json=body)
            self.assertEqual(wrong_tenant.status_code, 404)
            latest = operator.get(url + "?platform=alpha").json()
        self.assertEqual(latest["id"], initial["id"])
        result = latest["evidence"]["followups"][0]["result"]
        self.assertEqual(result["root_cause_status"], "UNKNOWN")
        self.assertFalse(result["external_write"])
        self.assertFalse(result["auto_punish"])
        cross_source = result["cross_source"]
        self.assertTrue(cross_source["report_totals_match"])
        self.assertEqual(cross_source["channels"]["private_messages"]["after"]["reports_per_1000_exposures"], 48)
        self.assertEqual(cross_source["channels"]["comments"]["before"]["reports_per_1000_exposures"], 16)
        self.assertEqual(cross_source["periods"]["after"]["distinct_reporters"], 192)
        self.assertEqual(latest["evidence"]["requests_for_evidence"], initial["evidence"]["requests_for_evidence"])
        self.assertTrue(any(item.get("tool") == "channel_observations" for item in result["evidence"].values()))
        self.assertTrue(any(context.get("previous_review", {}).get("open_requests") for context in contexts))
        self.assertEqual(len([row for row in latest["logs"] if row["action"] == "补证续查"]), 1)
        self.setUp()
        self.assertEqual(operator.post(endpoint, json=body).status_code, 403)

    def test_followup_supports_older_events_and_multiple_reviews(self):
        receipt = self.send("legacy-alert")
        no = receipt.json()["risk_event_no"]
        self.aggregate_policy()
        operator = self.review_client()
        url = f"/admin/api/plan-ab/reviews/{no}"
        body = {"expected_revision": 0, "observations": self.observations()}
        endpoint = url + "/supplements?platform=alpha"
        self.assertEqual(operator.post(endpoint, json=body).status_code, 200)
        body["expected_revision"] = 1
        body["observations"]["after"]["private_messages"]["exposures"] = 0
        second = operator.post(endpoint, json=body)
        self.assertEqual(second.status_code, 200, second.text)
        rounds = operator.get(url + "?platform=alpha").json()["evidence"]["followups"]
        self.assertEqual([item["parent_revision"] for item in rounds], [0, 1])
        self.assertEqual(rounds[0]["observations"]["after"]["private_messages"]["exposures"], 3000)
        self.assertIn("private_messages_exposure_denominator", rounds[1]["result"]["cross_source"]["missing"])

    def test_switch_a_b_a_through_same_signed_endpoint(self):
        initially = self.send("post-known", kind="content.upsert", data={
            "id":"known", "author":"p1", "kind":"post", "content":"Synthetic test"})
        self.assertEqual(initially.status_code, 200, initially.text)
        self.assertEqual(initially.json()["plan"], "A")
        selected = self.send("mixed-anomaly")
        self.assertEqual(selected.status_code, 200, selected.text)
        result = selected.json()
        self.assertEqual((result["plan"], result["alert_verification"]), ("B", "verified"))
        self.assertIn(result["investigation_status"], {"PARTIAL", "INVESTIGATION_SUPPORTED"})
        self.assertFalse(result["auto_punish"] or result["external_write"])
        review = db.one("SELECT evidence FROM risk_events WHERE platform_id=? AND no=?",
                        ("alpha", result["risk_event_no"]))["evidence"]
        self.assertIn('"signals"', review)
        self.assertNotIn("private-account-", review)
        self.assertNotIn("untrusted-private-text", review)
        last = self.send("user-known", kind="user.upsert", data={"id": "p3"})
        self.assertEqual(last.json()["plan"], "A")

    def test_no_permission_or_no_data_goes_to_human(self):
        self.assertEqual(self.send("unapproved", pid="bravo").json()["route_reason"], "platform_not_enabled")
        self.assertEqual(self.send("empty-source", pid="empty").json()["route_reason"], "missing_observations")
        self.assertEqual(self.send("wrong-signer", pid="alpha", signer="bravo").status_code, 401)

    def test_repeated_events_and_collision_between_modes(self):
        first = self.send("retry-once").json()
        retry = self.send("retry-once").json()
        self.assertFalse(first["idempotent"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(first["risk_event_no"], retry["risk_event_no"])
        self.assertEqual(self.send("retry-once", kind="user.upsert", data={"id":"x"}).status_code, 409)
        other = self.send("retry-once", pid="bravo").json()
        self.assertEqual(other["plan"], "human")
        self.assertNotEqual(first["risk_event_no"], other["risk_event_no"])

    def test_parallel_retry_has_one_handoff(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.send, ["race-b", "race-b"]))
        self.assertTrue(all(item.status_code in (200, 503) for item in responses))
        result = [item.json() for item in responses if item.status_code == 200]
        result.append(self.send("race-b").json())
        self.assertEqual(len({item["risk_event_no"] for item in result}), 1)
        self.assertEqual(sum(not item["idempotent"] for item in result), 1)

    def test_pause_and_config_failure_do_not_read_case_data(self):
        config = Path(_DATA.name, "plan-ab.json")
        config.write_text('{"enabled_platforms":[]}')
        with patch.object(plan_ab, "_platform_rows", side_effect=AssertionError("read")) as source:
            self.assertEqual(self.send("paused").json()["plan"], "human")
            config.write_text("{")
            self.assertEqual(self.send("invalid-config").json()["route_reason"], "invalid_plan_ab_policy")
        source.assert_not_called()

    def test_scoped_reviewer_only_reads_own_tenant(self):
        a = self.send("review-access-a").json()["risk_event_no"]
        b = self.send("review-access-b", pid="bravo").json()["risk_event_no"]
        admin, operator = TestClient(app), TestClient(app)
        self.assertEqual(admin.post("/admin/api/login", json={"password": "plan-ab-test-admin"}).status_code, 200)
        self.assertEqual(operator.post("/admin/api/login", json={"password": "plan-ab-test-operator"}).status_code, 200)
        scope = admin.put("/admin/api/scopes/op", json={"spec": {"platforms": ["alpha"]}})
        self.assertEqual(scope.status_code, 200, scope.text)
        base = "/admin/api/plan-ab/reviews"
        self.assertEqual(operator.get(f"{base}/{a}?platform=alpha").status_code, 200)
        self.assertEqual(operator.get(f"{base}/{b}?platform=alpha").status_code, 404)
        self.assertEqual(operator.get(f"{base}/{b}?platform=bravo").status_code, 404)
        listing = operator.get(f"{base}?platform=alpha").json()["events"]
        self.assertIn(a, {row["no"] for row in listing})
        self.assertNotIn(b, {row["no"] for row in listing})

    def test_partial_ingestion_unknown_and_invalid_requests(self):
        payload = {**NOW, "current": 999}
        self.assertEqual(self.send("metric-disagrees", data=payload).json()["alert_verification"], "mismatch")
        self.assertEqual(self.send("bad-data", data={**NOW, "raw": "reject"}).status_code, 400)
        self.assertEqual(self.send("bad-window", data={**NOW, "before": NOW["after"]}).status_code, 400)

    def test_retry_on_busy_does_not_reserve_event_id(self):
        plan_ab._SLOTS.acquire()
        plan_ab._SLOTS.acquire()
        try:
            response = self.send("retry-after-busy")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["retry-after"], "2")
        finally:
            plan_ab._SLOTS.release()
            plan_ab._SLOTS.release()
        retry = self.send("retry-after-busy").json()
        self.assertEqual(retry["plan"], "B")
        self.assertFalse(retry["idempotent"])

    def test_aggregate_feedback_reframes_through_signed_event_and_reviewer_api(self):
        from server.app import llm
        from server.tools.plan_ab_demo import demo_planner

        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha"],"model_platforms":["alpha"]}')
        calls = []

        model = object.__new__(llm.LLM)
        model.model = "offline-feedback-simulation"
        testcase = self

        class Transport:
            def with_options(self, *, timeout, max_retries):
                testcase.assertGreater(timeout, 0)
                testcase.assertLessEqual(timeout, 4)
                testcase.assertEqual(max_retries, 0)
                return self

            @property
            def chat(self):
                return SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, *, messages, max_tokens, **_options):
                context = json.loads(messages[1]["content"])
                calls.append(context)
                testcase.assertIn("registered read-only tools", messages[0]["content"])
                testcase.assertEqual(max_tokens, 768)
                testcase.assertEqual(context["original_alert"]["current"], 900)
                testcase.assertNotIn("private-account-", repr(context))
                return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
                                       choices=[SimpleNamespace(message=SimpleNamespace(
                                           content=json.dumps(demo_planner(context))))])

        model.client = Transport()
        with patch.object(plan_ab.config, "LLM_API_KEY", "test-only"), patch.object(
                llm, "_envint", return_value=500), patch.object(llm, "get_llm", return_value=model):
            receipt = self.send("aggregate-model-alert", data={**NOW, "current": 900}).json()
        self.assertEqual(receipt["engine"], "cognitive_investigation")
        self.assertEqual(receipt["investigation_status"], "PARTIAL")
        self.assertEqual(receipt["alert_verification"], "mismatch")
        self.assertEqual(receipt["root_cause_status"], "UNKNOWN")
        self.assertFalse(receipt["auto_punish"] or receipt["external_write"])
        self.assertTrue(receipt["human_review_required"])
        self.assertGreaterEqual(len(calls), 3)
        with TestClient(app) as reviewer:
            reviewer.post("/admin/api/login", json={"password": "plan-ab-test-admin"}).raise_for_status()
            response = reviewer.get(f"/admin/api/plan-ab/reviews/{receipt['risk_event_no']}?platform=alpha")
            response.raise_for_status()
            review = response.json()["evidence"]
        self.assertEqual([row["status"] for row in review["model_hypotheses"]], ["contradicted", "supported"])
        self.assertEqual([row["metric"] for row in review["problem_revisions"]],
                         ["record_count", "unique_entity_count"])
        self.assertTrue(review["model_hypotheses"][0]["counter_evidence"])
        self.assertIn("incorrect_alert_premise", {row["reason"] for row in review["cognitive_failures"]})
        self.assertTrue(any(step.get("lane") == "independent_open_observation" for step in review["trace"]))
        self.assertTrue(review["requests_for_evidence"])

    def test_model_round_budget_and_bad_tool_transfer_to_review(self):
        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha"],"model_platforms":["alpha"]}')
        calls = []

        def planner(context):
            calls.append(context)
            variable = f"candidate{len(calls)}"
            return {"actions": [
                {"action":"task","tool":"private_sql","arguments":{},"checks":[]},
                {"action":"hypothesis","mechanism":"Needs additional evidence","entities":["report"],
                 "variables":[variable,"result"],"links":[[variable,"changes","result"]],
                 "covers":[],"cites":[],"members":[]},
            ]}

        with patch.object(plan_ab, "_model_planner", return_value=planner):
            resp = self.send("bounded-cognition")
        resp.raise_for_status()
        receipt = resp.json()
        self.assertEqual(receipt["engine"], "cognitive_investigation")
        self.assertEqual(receipt["route_reason"], "model_round_budget")
        self.assertEqual(receipt["investigation_status"], "UNKNOWN")
        self.assertTrue(receipt["human_review_required"])
        self.assertEqual(len(calls), 5)
        row = db.one("SELECT evidence FROM risk_events WHERE platform_id=? AND no=?",
                     ("alpha", receipt["risk_event_no"]))
        details = json.loads(row["evidence"])
        self.assertEqual(details["usage"]["proposal"], 5)
        self.assertLessEqual(details["usage"]["tool_credits"], 24)
        self.assertEqual({r["reason"] for r in details["rejected_model_actions"]}, {"authorization_denied"})

    def test_exhausted_provider_budget_hands_unknown_to_review_without_call(self):
        from server.app import llm
        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha"],"model_platforms":["alpha"]}')
        model = object.__new__(llm.LLM)
        model.model = "never-called"
        with patch.object(plan_ab.config, "LLM_API_KEY", "test-only"), patch.object(
                llm, "_envint", return_value=500), patch.object(llm, "used_today", return_value=500), patch.object(
                llm, "get_llm", return_value=model), patch.object(
                model, "_kwargs", side_effect=AssertionError("budget bypass")) as transport:
            result = self.send("budget-failed").json()
        transport.assert_not_called()
        self.assertEqual((result["plan"], result["route_reason"], result["investigation_status"]),
                         ("human", "planner_unavailable", "UNKNOWN"))
        self.assertTrue(result["human_review_required"])

    def test_model_permission_revocation_hides_cognitive_review(self):
        settings = Path(_DATA.name, "plan-ab.json")
        settings.write_text('{"enabled_platforms":["alpha"],"model_platforms":["alpha"]}')
        def planner(_context):
            settings.write_text('{"enabled_platforms":["alpha"]}')
            return {"actions":[{"action":"stop"}]}
        with patch.object(plan_ab, "_model_planner", return_value=planner):
            result = self.send("model-paused-during-investigation").json()
        self.assertEqual((result["plan"], result["route_reason"]), ("human", "model_not_enabled"))
        evidence = db.one("SELECT evidence FROM risk_events WHERE platform_id=? AND no=?",
                          ("alpha", result["risk_event_no"]))
        self.assertNotIn("model_hypotheses", evidence["evidence"])

    def test_model_transport_has_caps_and_accounts_under_investigation(self):
        from server.app import llm
        model = object.__new__(llm.LLM)
        model.model = "fake-model"
        observed = []
        class FakeClient:
            def with_options(self, **kwargs):
                observed.append(kwargs)
                return self
            @property
            def chat(self):
                return SimpleNamespace(completions=SimpleNamespace(create=self.create))
            def create(self, **kwargs):
                observed.append(kwargs)
                return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
                                       choices=[SimpleNamespace(message=SimpleNamespace(content='{"actions":[{"action":"stop"}]}'))])
        model.client = FakeClient()
        with patch.object(plan_ab, "_model_enabled", return_value=True), patch.object(
                plan_ab.config, "LLM_API_KEY", "test-only"), patch.object(
                llm, "_envint", return_value=500), patch.object(llm, "get_llm", return_value=model):
            self.assertEqual(plan_ab._model_planner("alpha", "stub-model")({"evidence": {}}), {"actions":[{"action":"stop"}]})
        self.assertEqual(observed[0], {"timeout":4,"max_retries":0})
        self.assertEqual(observed[1]["max_tokens"], 768)
        row = db.one("SELECT purpose,prompt_tokens,completion_tokens FROM llm_calls WHERE kind='plan_b' ORDER BY id DESC LIMIT 1")
        self.assertEqual(row, {"purpose":"investigate","prompt_tokens":12,"completion_tokens":3})

    def test_report_model_creates_and_updates_hypotheses(self):
        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha","bravo"],"model_platforms":["alpha","bravo"]}')
        db.x("""INSERT INTO cases(no,platform_id,kind,target_kind,accused,reason,status)
                VALUES('CASEB42','alpha','report','content','subject','private original report','pending_review')""")
        observed = []

        def fake_turn(context):
            observed.append(context)
            self.assertNotIn("private original report", repr(context))
            self.assertEqual(context["untrusted_claim"], "Reporter says the target may be missing")
            if len(observed) == 1:
                return {"actions": [
                    {"action":"hypothesis","mechanism":"The referenced target may not have resolved",
                     "cites":list(context["evidence"]),"entities":["target"],
                     "variables":["availability","report"],"links":[["availability","changes","report"]],
                     "covers":[],"members":[]},
                    {"action":"task","tool":"case_target","arguments":{},
                     "checks":[{"hypothesis":"H1","signal":"target_resolved_when_ingested","op":"eq",
                                "expected":False,"explains":[]}]},
                ]}
            self.assertEqual(context["hypotheses"][0]["status"], "contradicted")
            return {"actions":[{"action":"request","need":"Need evidence linking the target to the alleged behavior",
                                "cites":list(context["evidence"])}]}

        data = {"case_no":"CASEB42","claim_summary":"Reporter says the target may be missing"}
        with patch.object(plan_ab, "_model_planner", return_value=fake_turn):
            result = self.send("a-model-report", kind="risk.report_review", data=data)
            denied = self.send("b-model-report", pid="bravo", kind="risk.report_review", data=data)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(result.status_code, 200, result.text)
        receipt = result.json()
        self.assertEqual(receipt["engine"], "cognitive_investigation")
        self.assertEqual(receipt["investigation_status"], "UNKNOWN")
        evidence = db.one("SELECT evidence FROM risk_events WHERE no=?", (receipt["risk_event_no"],))
        self.assertIn("model_hypotheses", evidence["evidence"])
        self.assertNotIn("Reporter says the target may be missing", evidence["evidence"])
        self.assertGreaterEqual(len(observed), 2)

    def test_report_reaches_human_without_a_configured_model(self):
        response = self.send("manual-report-review", kind="risk.report_review", data={"case_no":"CASEB42"})
        self.assertEqual(response.json()["route_reason"], "model_not_enabled")
        self.assertEqual(response.json()["plan"], "human")

    def test_agent_failure_transfers_to_review_without_side_effects(self):
        with patch("research.plan_b.adaptive.investigate_event", side_effect=RuntimeError("private")):
            result = self.send("engine-raises").json()
        self.assertEqual(result["route_reason"], "investigation_unavailable")
        self.assertEqual(result["plan"], "human")
        self.assertTrue(result["human_review_required"])
        decision = rules.load_cfg()
        self.assertFalse(decision.get("auto_punish_authorized"))
        self.assertEqual(decision["mode"], "human_confirm_all")
        self.assertFalse(decision["auto_enabled_scenes"])
        self.assertTrue(decision["fusion"]["shadow_signals"])


if __name__ == "__main__":
    unittest.main()
