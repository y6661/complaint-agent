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

from app import db, investigator, rules, watch  # noqa: E402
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
        cls.real_llm = watch.llm_check  # 不调真实模型：没单独设定的测试一律当“拿不准”
        watch.llm_check = lambda orig, item: {"decision": "uncertain", "reason": "测试", "quote": ""}

    @classmethod
    def tearDownClass(cls):
        investigator.investigate = cls.real_a
        watch.llm_check = cls.real_llm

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

    def _post(self, author, text, at=None):
        Watch.N += 1
        pid = f"C39{Watch.N:02d}"
        db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (pid, "comment", "P1001", author, "摄影", "", text, at or db.now()))
        return pid

    def _dm(self, sender, receiver, text, at=None):
        Watch.N += 1
        mid = f"M39{Watch.N:02d}"
        db.x("INSERT INTO c_messages(id,sender,receiver,content,created_at) VALUES(?,?,?,?,?)",
             (mid, sender, receiver, text, at or db.now()))
        return mid

    def _events(self, account):
        return [e for e in db.q("SELECT * FROM risk_events WHERE source='watch'") if account in (e["evidence"] or "")]

    def test_llm_layer_checks_every_new_action_within_window(self):
        case, _ = self.new_case("scan_user_a")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        seen = []
        real = watch.llm_check
        watch.llm_check = lambda orig, item: (seen.append(item["text"]) or
                                              {"decision": "violation" if "十天" in item["text"] else "no_violation",
                                               "reason": "延续威胁", "quote": ""})
        try:
            later = watch._later(minutes=5)
            self._post("scan_user_a", "今天拍了几张照片", at=later)
            self._dm("scan_user_a", "lu_xiaolu", "十天后你就知道了", at=later)
            out = watch.scan(now=watch._later(minutes=10))
        finally:
            watch.llm_check = real
        self.assertEqual(out["llm_checks"], 2)            # 每条新动作都交模型
        self.assertEqual(len(seen), 2)
        self.assertEqual(out["reported"], 1)              # 只有判违规的那条上报
        evs = self._events("scan_user_a")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["severity"], "high")
        self.assertIn("监测发现新线索", self.actions(case))
        self.assertEqual(watch.scan(now=watch._later(minutes=11))["actions"], 0)  # 不重复扫

    def test_rules_layer_after_llm_window_uses_rules_only(self):
        case, _ = self.new_case("scan_user_b")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        calls = []
        real = watch.llm_check
        watch.llm_check = lambda orig, item: calls.append(1) or {"decision": "violation", "reason": "", "quote": ""}
        try:
            day2 = watch._later(days=2)
            self._post("scan_user_b", "普通的一句话", at=day2)
            self._post("scan_user_b", "加我联系 13812345678 详聊", at=day2)
            for i in range(3):
                self._dm("scan_user_b", "lu_xiaolu", f"在吗{i}", at=day2)
            out = watch.scan(now=watch._later(days=2, minutes=5))
        finally:
            watch.llm_check = real
        self.assertEqual(calls, [])                       # 超过 3 小时不再调模型
        self.assertEqual(out["llm_checks"], 0)
        texts = " ".join(e["evidence"] for e in self._events("scan_user_b"))
        self.assertIn("13812345678", texts)              # 命中硬规则（手机号）
        self.assertIn("私信", texts)                      # 24 小时内给举报人 3 条私信
        self.assertNotIn("普通的一句话", texts)

    def test_watch_ends_after_rules_window(self):
        case, _ = self.new_case("scan_user_c")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        out = watch.scan(now=watch._later(days=8))
        self.assertGreaterEqual(out["closed"], 1)           # 其他测试留下的监测也会一起到期
        self.assertIn("监测期满，无异常", self.actions(case))
        self.assertEqual(watch.scan(now=watch._later(days=9))["closed"], 0)

    def test_pending_candidate_is_not_scanned(self):
        case, _ = self.new_case("scan_user_d")
        watch.start(rules.get_case(case["id"]), "B 建议", "agent_b", approve=False)
        self._post("scan_user_d", "加我 13812345678", at=watch._later(minutes=5))
        self.assertEqual(watch.scan(now=watch._later(minutes=10))["actions"], 0)

    def test_check_log_keeps_reason_for_passed_items(self):
        case, _ = self.new_case("scan_user_e")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        real = watch.llm_check
        watch.llm_check = lambda orig, item: {"decision": "no_violation", "reason": "普通分享，没有针对任何人", "quote": ""}
        try:
            self._post("scan_user_e", "周末去拍了日落", at=watch._later(minutes=5))
            out = watch.scan(now=watch._later(minutes=10))
        finally:
            watch.llm_check = real
        self.assertEqual(out["reported"], 0)
        checks = watch.active("scan_user_e")[0]["checks"]
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["result"], "passed")          # 放过的也留下判断和理由，之后可以回查
        self.assertEqual(checks[0]["reason"], "普通分享，没有针对任何人")
        self.assertEqual(checks[0]["layer"], "llm")

    def test_llm_failure_goes_to_human_instead_of_slipping_through(self):
        case, _ = self.new_case("scan_user_f")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        real = watch.llm_check
        watch.llm_check = lambda orig, item: {"decision": "uncertain", "reason": "模型调用失败", "quote": "", "error": True}
        try:
            self._dm("scan_user_f", "lu_xiaolu", "你等着", at=watch._later(minutes=5))
            out = watch.scan(now=watch._later(minutes=10))
        finally:
            watch.llm_check = real
        self.assertEqual(out["errors"], 1)
        evs = self._events("scan_user_f")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["severity"], "normal")
        self.assertIn("需人工查看", evs[0]["evidence"])
        self.assertIn("监测需人工查看", self.actions(case))
        self.assertEqual(watch.active("scan_user_f")[0]["checks"][0]["result"], "needs_human")

    def test_late_arriving_data_is_still_checked(self):
        case, _ = self.new_case("scan_user_g")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        watch.scan(now=watch._later(minutes=30))                  # 先扫一次，什么都没有
        # 平台推送延迟：这条私信 10 分钟时发的，30 分钟扫完之后才推过来
        self._dm("scan_user_g", "lu_xiaolu", "加我微信 13812345678 私聊", at=watch._later(minutes=10))
        out = watch.scan(now=watch._later(minutes=35))
        self.assertEqual(out["actions"], 1)
        self.assertIn("13812345678", " ".join(e["evidence"] for e in self._events("scan_user_g")))
        self.assertEqual(watch.scan(now=watch._later(minutes=40))["actions"], 0)  # 不重复扫

    def test_content_before_watch_started_is_ignored(self):
        case, _ = self.new_case("scan_user_h")
        self._post("scan_user_h", "加我 13812345678", at="2000-01-01 00:00:00")
        watch.start(rules.get_case(case["id"]), "证据不足", "staff:x")
        self.assertEqual(watch.scan(now=watch._later(minutes=10))["actions"], 0)

    def test_monitor_prompt_shares_policy_and_does_not_trust_report(self):
        from app import agent_b, config
        from app.policy import JUDGE_POLICY
        self.assertIn(JUDGE_POLICY, watch.LLM_PROMPT)
        self.assertIn(JUDGE_POLICY, agent_b.PROMPT.format(community=config.COMMUNITY_NAME))
        self.assertIn("十天后你就知道了", watch.LLM_PROMPT)        # 含糊话不算威胁（S0169）
        self.assertIn("没有被证实", watch.LLM_PROMPT)

    def test_audit_says_who_chose_to_watch(self):
        case, _ = self.new_case("watch_user_f")
        watch.apply_follow_up(rules.get_case(case["id"]), ["watch_accused"], "staff:x")
        row = db.one("SELECT * FROM audit WHERE case_id=? AND action='持续监测被举报人'", (case["id"],))
        self.assertIn("审核员", str(row))


if __name__ == "__main__":
    unittest.main()
