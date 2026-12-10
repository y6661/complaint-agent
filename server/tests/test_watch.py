"""证据不足时持续监测被举报人（V2.3.1）。不调用真实模型。

运行：python -m tests.test_watch
"""
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["STAFF_TOKENS"] = "rev2:admin:test-rev2-token"
os.environ["LLM_API_KEY"] = "fake"
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ.pop("AGENT_B_SHADOW", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import agent_b, community, db, investigator, rules, watch  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Admin-Token": "test-admin-token"}
H2 = {"X-Admin-Token": "test-rev2-token"}


def verdict(follow_up=(), decision="no_violation", conf=0.95):
    def a(case):
        return {"decision": decision, "confidence": conf, "summary": "站内查不到举报说的内容", "reasoning": "证据已删除，库里没有",
                "evidence": [{"source": "content", "id": case["target_id"], "quote": case["_quote"], "role": "context"}],
                "scenario": "harassment", "follow_up": list(follow_up),
                "trace": [{"tool": "get_content", "args": {"id": case["target_id"]}}],
                "rule_id": "R-HARASS" if decision == "violation" else ""}
    return a


class Watch(unittest.TestCase):
    N = 0

    @classmethod
    def setUpClass(cls):
        cls.real_a = investigator.investigate

    @classmethod
    def tearDownClass(cls):
        investigator.investigate = cls.real_a

    def new_case(self, accused):
        Watch.N += 1
        cid = f"C38{Watch.N:02d}"
        text = f"今天天气不错，第{Watch.N}次来这里。"
        db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (cid, "comment", "P1001", accused, "摄影", "", text, db.now()))
        case = rules.create_case("lu_xiaolu", None, cid, "他在评论区一直喷我", None, "harassment")
        return case, text

    def run_case(self, accused, a):
        case, text = self.new_case(accused)
        investigator.investigate = lambda c, *_: a({**c, "_quote": text})
        rules.process(case["id"])
        return rules.get_case(case["id"])

    def staff_dismiss(self, case, **body):
        """双人复核：两位审核员给出相同意见才结案。"""
        c = TestClient(app)
        for h in (H, H2):
            r = c.post(f"/admin/api/cases/{case['id']}/dismiss", headers=h, json={"reason": "证据不足", **body})
            self.assertEqual(r.status_code, 200, r.text)
            if rules.get_case(case["id"])["status"] == "dismissed":
                return
        self.fail("两位审核员驳回后仍未结案")

    def actions(self, case):
        return [r["action"] for r in db.q("SELECT action FROM audit WHERE case_id=? ORDER BY id", (case["id"],))]

    def test_follow_up_only_kept_for_no_violation(self):
        cfg = rules.load_cfg()
        v, _ = rules.validate_verdict({"decision": "no_violation", "confidence": 0.9, "evidence": [],
                                       "follow_up": ["watch_accused", "ban_now", "watch_accused"]}, cfg)
        self.assertEqual(v["follow_up"], ["watch_accused"])
        v, _ = rules.validate_verdict({"decision": "violation", "rule_id": "R-HARASS", "confidence": 0.9, "evidence": [],
                                       "follow_up": ["watch_accused"]}, cfg)
        self.assertEqual(v["follow_up"], [])

    def test_insufficient_evidence_starts_watch_and_next_case_escalates(self):
        first = self.run_case("watch_user_a", verdict(["watch_accused"]))
        if first["status"] == "pending_review":  # 复核闸门可能要求人工：人工驳回时照研判建议办
            self.staff_dismiss(first)
        self.assertEqual(rules.get_case(first["id"])["status"], "dismissed")
        recs = watch.active("watch_user_a")
        self.assertEqual(len(recs), 1)
        self.assertIn(first["no"], recs[0]["cases"])
        self.assertIn("持续监测被举报人", self.actions(first))
        # 观察期内再被举报：提级、写明关联案件，研判判不违规也不自动驳回
        second = self.run_case("watch_user_a", verdict())
        self.assertEqual(second["status"], "pending_review")
        self.assertEqual(second["priority"], 0)
        self.assertIn("被举报人在监测期", self.actions(second))
        detail = TestClient(app).get(f"/admin/api/cases/{second['id']}", headers=H).json()
        self.assertIn(first["no"], detail["watch"][0]["cases"])

    def test_no_follow_up_no_watch(self):
        case = self.run_case("watch_user_b", verdict())
        if case["status"] == "pending_review":
            self.staff_dismiss(case)
        self.assertEqual(watch.active("watch_user_b"), [])

    def test_staff_choice_overrides_and_warning_sent_once(self):
        case = self.run_case("watch_user_c", verdict(["watch_accused", "warn_reporter"], conf=0.5))  # 置信度低 → 人工
        self.assertEqual(case["status"], "pending_review")
        self.staff_dismiss(case, watch_accused=False, warn_reporter=True)
        self.assertEqual(watch.active("watch_user_c"), [])  # 审核员取消了监测
        notes = db.q("SELECT content FROM c_notifications WHERE user='lu_xiaolu' AND content=?", (watch.WARNING,))
        self.assertEqual(len(notes), 1)
        self.assertFalse(watch.warn_reporter(rules.get_case(case["id"]), "staff:x"))  # 同一案件只发一次

    def test_b_shadow_suggestion_is_only_a_candidate(self):
        case, _ = self.new_case("watch_user_d")
        rec = watch.start(rules.get_case(case["id"]), "B 调查建议", "agent_b", approve=False)
        self.assertEqual(rec["status"], "pending")
        self.assertEqual(watch.active("watch_user_d"), [])  # 人工审核前不生效

    def test_watch_extends_instead_of_duplicating(self):
        case, _ = self.new_case("watch_user_e")
        c = rules.get_case(case["id"])
        watch.start(c, "第一次", "staff:x")
        db.x("UPDATE risk_assets SET expires_at='2000-01-01 00:00:00' WHERE type='account' AND norm_value='watch_user_e'")
        self.assertEqual(watch.active("watch_user_e"), [])  # 过期即不生效
        watch.start(c, "第二次", "staff:x")
        recs = watch.active("watch_user_e")
        self.assertEqual(len(recs), 1)
        self.assertGreater(recs[0]["expires_at"], db.now())
        self.assertEqual(db.one("SELECT COUNT(*) n FROM risk_assets WHERE type='account' AND norm_value='watch_user_e'")["n"], 1)


if __name__ == "__main__":
    unittest.main()
