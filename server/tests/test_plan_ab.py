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
                        db.x("""INSERT INTO cases(platform_id,kind,reporter,target_kind,scenario,created_at,reason)
                                VALUES(?,'report',?,'content',?,?,?)""",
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

    def test_aggregate_alert_routes_into_model_with_verified_metrics(self):
        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha"],"model_platforms":["alpha"]}')

        def fake_turn(context):
            self.assertEqual(context["original_alert"]["baseline"], 192)
            self.assertTrue(context["evidence"])
            if context["model_hypotheses"]:
                self.assertEqual(context["model_hypotheses"][0]["status"], "supported")
                return {"action":"stop"}
            return {"action":"hypothesis","mechanism":"The share tagged fraud increased",
                    "cites":list(context["evidence"]), "revises":None,
                    "test":{"operator":"category","fields":["scenario"],"label":["fraud"],"prediction":"increase"}}

        with patch.object(plan_ab, "_model_planner", return_value=fake_turn):
            receipt = self.send("aggregate-model-alert").json()
        self.assertEqual(receipt["engine"], "model_investigation")
        self.assertEqual(receipt["investigation_status"], "PARTIAL")
        self.assertEqual(receipt["root_cause_status"], "UNKNOWN")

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
                                       choices=[SimpleNamespace(message=SimpleNamespace(content='{"action":"stop"}'))])
        model.client = FakeClient()
        with patch.object(plan_ab, "_model_enabled", return_value=True), patch.object(
                plan_ab.config, "LLM_API_KEY", "test-only"), patch.object(
                llm, "_envint", return_value=500), patch.object(llm, "get_llm", return_value=model):
            self.assertEqual(plan_ab._model_planner("alpha", "stub-model")({"evidence": {}}), {"action":"stop"})
        self.assertEqual(observed[0], {"timeout":4,"max_retries":0})
        self.assertEqual(observed[1]["max_tokens"], 768)
        row = db.one("SELECT purpose,prompt_tokens,completion_tokens FROM llm_calls WHERE kind='plan_b'")
        self.assertEqual(row, {"purpose":"investigate","prompt_tokens":12,"completion_tokens":3})

    def test_report_model_creates_and_updates_hypotheses(self):
        Path(_DATA.name, "plan-ab.json").write_text(
            '{"enabled_platforms":["alpha","bravo"],"model_platforms":["alpha","bravo"]}')
        db.x("""INSERT INTO cases(no,platform_id,kind,target_kind,accused,reason)
                VALUES('CASEB42','alpha','report','content','subject','private original report')""")
        observed = []

        def fake_turn(context):
            observed.append(context)
            self.assertNotIn("private original report", repr(context))
            self.assertEqual(context["untrusted_claim"], "Reporter says the target may be missing")
            if len(observed) == 1:
                return {"action":"hypothesis","mechanism":"The referenced target may not have resolved",
                        "cites":list(context["evidence"]),"revises":None,
                        "test":{"fact":"target_resolved_when_ingested","equals":False}}
            self.assertEqual(context["model_hypotheses"][0]["status"], "contradicted")
            return {"action":"request_evidence","need":"Need evidence linking the target to the alleged behavior",
                    "cites":list(context["evidence"])}

        data = {"case_no":"CASEB42","claim_summary":"Reporter says the target may be missing"}
        with patch.object(plan_ab, "_model_planner", return_value=fake_turn):
            result = self.send("a-model-report", kind="risk.report_review", data=data)
            denied = self.send("b-model-report", pid="bravo", kind="risk.report_review", data=data)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(result.status_code, 200, result.text)
        receipt = result.json()
        self.assertEqual(receipt["engine"], "model_investigation")
        self.assertEqual(receipt["investigation_status"], "UNKNOWN")
        evidence = db.one("SELECT evidence FROM risk_events WHERE no=?", (receipt["risk_event_no"],))
        self.assertIn("model_hypotheses", evidence["evidence"])
        self.assertNotIn("Reporter says the target may be missing", evidence["evidence"])
        self.assertEqual(len(observed), 2)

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
