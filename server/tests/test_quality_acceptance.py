"""Offline regression checks for review, evaluation and operational changes."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest

_DATA = tempfile.TemporaryDirectory(prefix="complaint-quality-")
os.environ.update(DATA_DIR=_DATA.name, APP_ENV="test", ADMIN_TOKEN="quality-test-admin-password",
                  DEMO_MODE="0", WX_APPID="", WX_SECRET="", STAFF_TOKENS="", LLM_API_KEY="", DEEPSEEK_API_KEY="",
                  SCHEDULER_ENABLED="0")
from server.app import db, fraud_context, investigator, rules, scheduler, vectors
from server.tools import blind_review


class QualityAcceptance(unittest.TestCase):
    def test_idle_case_sweep_after_restart_preserves_high_risk_protection(self):
        pending = db.x("""INSERT INTO cases(no,kind,status,platform_id,actions) VALUES(?,?,?,?,?)""",
                       ("QA-PENDING", "report", "needs_evidence", "default",
                        '{"evidence_deadline":"2000-01-01 00:00:00"}'))
        high = db.x("""INSERT INTO cases(no,kind,status,scenario,platform_id,actions) VALUES(?,?,?,?,?,?)""",
                    ("QA-PROTECTED", "report", "pending_review", "fraud", "default",
                     '{"protect_hidden":["fixture"],"protect":{"until":"2000-01-01 00:00:00"}}'))
        db.x("DELETE FROM scheduler_runs WHERE task='case_sweep'")
        rules.requeue_pending()
        run = scheduler.case_tick()
        self.assertTrue(run["ok"])
        self.assertEqual(rules.get_case(pending)["status"], "closed_insufficient")
        self.assertEqual(rules.get_case(high)["actions"]["protect_hidden"], ["fixture"])
        self.assertIn("QA-PROTECTED", run["detail"]["extended"])
        self.assertIsNone(scheduler.case_tick())

    def test_tenant_cache_excludes_other_platform_and_honors_expiry(self):
        now = "2030-01-01 08:00:00"
        expiry = "2030-01-01 08:01:00"
        common = {"kb": "policy", "data_source": "policy_doc"}
        public = vectors.add(text="shared guidance", platform="", ref="qa-public", **common)
        private = vectors.add(text="synthetic alert label", platform="alpha", ref="qa-private", expires_at=expiry, **common)
        foreign = vectors.add(text="other tenant", platform="bravo", ref="qa-foreign", **common)
        def search(platform, when):
            return {row["id"] for row in vectors.search("alert guidance", ["policy"], 10, platform=platform, now=when)}
        self.assertEqual(search("alpha", now), {public, private})
        self.assertEqual(search("bravo", now), {public, foreign})
        self.assertEqual(search("alpha", "2030-01-01 08:01:01"), {public})
        self.assertEqual(search("alpha", now), {public, private})
        vectors.set_status(public, "removed", "staff:test")
        self.assertEqual(search("alpha", now), {private})

    def test_fraud_hard_examples_keep_protective_and_solicitation_cues(self):
        samples = [
            ("反诈提醒：收到假客服短信后请勿转账。", {"warning"}),
            ("我昨天被骗，在哪里报案？", {"victim_request"}),
            ("骗子原话：先给我转账。我把聊天截图交给了警方。", {"attributed_report", "payment_instruction"}),
            ("警方通报：又发生一起冒充客服诈骗。", {"attributed_report"}),
            ("先给我转账，付款后保证返利。", {"payment_instruction"}),
            ("反诈提醒看这里，马上给我转账验证身份。", {"warning", "payment_instruction"}),
            ("今天发布了新版本。", set()),
        ]
        for text, expected in samples:
            with self.subTest(text=text):
                self.assertTrue(expected <= set(fraud_context.cues([text])))
                if not expected:
                    self.assertEqual(fraud_context.cues([text]), [])

    def test_fraud_context_reaches_model_prompt_without_changing_its_verdict(self):
        case = {"no": "QA-FRAUD", "scenario": "fraud", "reporter": "reader", "accused": "author",
                "target_kind": "content", "target_id": "fixture", "reason": "synthetic report",
                "created_at": "2026-01-01 12:00:00", "platform_id": "default",
                "prescreen": {"fraud_context_cues": ["warning", "attributed_report"]}}
        response = SimpleNamespace(content="", tool_calls=[{
            "id": "call1", "name": "submit_verdict", "arguments": '{"decision":"uncertain"}'}])
        with patch.object(investigator, "get_llm") as planner:
            planner.return_value.chat.return_value = response
            result = investigator._investigate(case)
            messages = planner.return_value.chat.call_args.args[0]
        self.assertEqual(result["decision"], "uncertain")
        self.assertIn("引语归属", messages[0]["content"])
        self.assertIn("attributed_report", messages[1]["content"])

    def test_workers_claim_duplicates_only_once(self):
        cid = db.x("INSERT INTO cases(no,kind,status,platform_id) VALUES(?,?,?,?)",
                   ("QA-QUEUE", "report", "received", "default"))
        with patch.dict(os.environ, {"CASE_WORKERS": "2"}), \
                patch.object(rules, "prescreen", return_value={"next": "human", "reason": "fixture"}) as screen:
            rules.process_async(cid)
            rules.process_async(cid)
            rules._queue.join()
            self.assertEqual(rules._workers_started, 2)
        screen.assert_called_once()
        self.assertEqual(rules.get_case(cid)["status"], "pending_review")

    def test_blind_same_cases_and_metric_denominators(self):
        root = Path(_DATA.name)
        cases, reports, key, packet, judgments = (root / name for name in ("cases", "reports", "key", "packet", "judges"))
        blind_review.write(cases, {"data_kind": "synthetic", "cases": [
            {"case_id": "c1", "case_text": "fixture 1", "findings": ["f1"], "root_cause": "cause"},
            {"case_id": "c2", "case_text": "fixture 2", "findings": [], "root_cause": "UNKNOWN"},
        ]})
        blind_review.write(reports, [
            {"case_id": case, "arm": arm, "findings": [{"id": "f1", "evidence": "e1"}] if case == "c1" else [],
             "root_cause": "cause" if case == "c1" or arm == "plan_a" else "UNKNOWN",
             "human_seconds": 10 if arm == "human" else None}
            for case in ("c1", "c2") for arm in blind_review.ARMS
        ])
        blind_review.prepare(cases, reports, key, packet)
        visible = blind_review.read(packet)
        self.assertEqual(len(visible), 8)
        self.assertTrue(all(set(item) == {"blind_id", "case_text", "root_cause", "findings"} for item in visible))
        blind_review.write(judgments, [{"blind_id": item["blind_id"],
                                        "accepted_findings": [f["id"] for f in item["findings"]],
                                        "cause_supported": item["case_text"] == "fixture 1"} for item in visible])
        scored = blind_review.score(key, packet, judgments)
        self.assertEqual(scored["arms"]["plan_a"]["wrong_attribution_rate"]["value"], 0.5)
        self.assertEqual(scored["arms"]["plan_b"]["correct_abstention_rate"]["value"], 1)
        self.assertIsNone(scored["arms"]["plan_b"]["cost_cny"]["mean"])
        packet.write_text(json.dumps(visible), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "frozen"):
            blind_review.score(key, packet, judgments)


if __name__ == "__main__":
    unittest.main()
