"""B 调查 Agent 接入案件的测试（影子运行；不调用真实模型，用脚本化的规划函数代替）。

运行：python -m tests.test_agent_b
"""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["LLM_API_KEY"] = "fake"
os.environ["SCHEDULER_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import agent_b, db, investigator, rules  # noqa: E402
from app.main import app  # noqa: E402

A_VERDICT = {"decision": "violation", "rule_id": "R-HARASS", "severity": "normal", "confidence": 0.95,
             "summary": "辱骂", "reasoning": "针对人",
             "evidence": [{"source": "content", "id": "C2001", "quote": "你这种人也配玩摄影", "role": "violation"}]}


def fake_a(case):
    return {**A_VERDICT, "evidence": [{**A_VERDICT["evidence"][0], "id": case["target_id"]}], "scenario": "harassment", "trace": [{"tool": "get_content", "args": {"id": case["target_id"]}}]}


def scripted(quote="你这种人也配玩摄影", decision="violation", bad_object=False):
    """第 1 轮：两个竞争假设 + 一个能区分的检验；第 2 轮：给结论。"""
    def plan(ctx):
        target_ref = next(ref for ref, e in ctx["evidence"].items() if e["tool"] == "read_target")
        if not ctx["hypotheses"]:
            actions = [
                {"action": "hypothesis", "mechanism": "被举报人针对举报人本人辱骂", "entities": [], "variables": ["accused", "reporter"],
                 "links": [["accused", "insults", "reporter"]], "covers": [], "cites": [target_ref], "members": []},
                {"action": "hypothesis", "mechanism": "只是对作品的激烈批评，不针对人", "entities": [], "variables": ["accused", "work"],
                 "links": [["accused", "criticizes", "work"]], "covers": [], "cites": [target_ref], "members": []},
                {"action": "task", "tool": "read_thread", "arguments": {}, "checks": [
                    {"hypothesis": "H1", "signal": "accused_posts", "op": "ge", "expected": 1, "explains": []},
                    {"hypothesis": "H2", "signal": "accused_posts", "op": "le", "expected": 0, "explains": []}]},
            ]
            if bad_object:
                actions.append({"action": "task", "tool": "read_content", "arguments": {"object": "c999"}, "checks": []})
            return {"actions": actions}
        return {"actions": [{"action": "conclude", "decision": decision, "rule": "R-HARASS" if decision == "violation" else "",
                             "reason": "原文直接贬低举报人本人，不是评价作品", "hypotheses": ["H1"], "support": [target_ref],
                             "counter": [], "quotes": [{"ref": target_ref, "quote": quote}] if quote else []}]}
    return plan


class AgentBCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real_a = investigator.investigate
        investigator.investigate = fake_a
        agent_b.SYNC = True

    @classmethod
    def tearDownClass(cls):
        investigator.investigate = cls.real_a
        agent_b.SYNC = False
        agent_b.PLANNER = None

    N = 0

    def new_case(self):
        """每个测试一条新评论，避免和前面的举报合并。"""
        AgentBCase.N += 1
        cid = f"C29{AgentBCase.N:02d}"
        db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (cid, "comment", "P1001", "baozao_laoge", "摄影", "", f"拍的什么垃圾，你这种人也配玩摄影？第{AgentBCase.N}次说你。", db.now()))
        return rules.create_case("lu_xiaolu", None, cid, "他在我帖子下骂我", None, "harassment")

    def test_shadow_off_by_default(self):
        os.environ.pop("AGENT_B_SHADOW", None)
        case = self.new_case()
        rules.process(case["id"])
        self.assertEqual(rules.get_case(case["id"])["verdict"]["decision"], "violation")  # A 跑过了
        self.assertIsNone(db.one("SELECT 1 FROM agent_b_shadow WHERE case_id=?", (case["id"],)))

    def test_shadow_records_b_without_changing_case(self):
        agent_b.PLANNER = scripted()
        case = self.new_case()
        with patch.dict(os.environ, {"AGENT_B_SHADOW": "1"}):
            rules.process(case["id"])
        row = db.one("SELECT * FROM agent_b_shadow WHERE case_id=?", (case["id"],))
        self.assertEqual((row["a_decision"], row["b_decision"], row["agree"], row["quotes_verified"]),
                         ("violation", "violation", 1, 1), row["error"])
        self.assertEqual(row["b_rule"], "R-HARASS")
        after = rules.get_case(case["id"])
        self.assertEqual(after["verdict"]["decision"], "violation")  # 案件里仍是 A 的意见
        self.assertFalse(any(a["actor"] == "agent_b" for a in db.q("SELECT actor FROM audit WHERE case_id=?", (case["id"],))))
        detail = agent_b.detail(row["id"])["report"]
        self.assertEqual([h["id"] for h in detail["hypotheses"]], ["H1", "H2"])
        self.assertEqual(detail["conclusion"]["quotes"][0]["quote"], "你这种人也配玩摄影")

    def test_wrapped_model_format_is_normalized(self):
        """真实模型常把动作写成 {"hypothesis": {...}}、关系词写中文、explains 写自由文本，还会漏写 covers/members。"""
        flat = scripted()

        def wrapped(ctx):
            out = []
            for a in flat(ctx)["actions"]:
                kind = a.pop("action")
                if kind == "hypothesis":
                    a.pop("covers"), a.pop("members")
                    a["links"] = [[x[0], "辱骂" if i == 0 else x[1], x[2]] for i, x in enumerate(a["links"])]
                if kind == "task":
                    a["checks"] = [{**c, "explains": ["被举报人是否持续针对"]} for c in a["checks"]]
                    a["extra"] = "ignored"
                out.append({kind: a})
            return {"actions": out}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), wrapped)
        self.assertEqual(report["rejections"], [])
        self.assertEqual([h["id"] for h in report["hypotheses"]], ["H1", "H2"])
        self.assertEqual(report["conclusion"]["decision"], "violation")

    def test_array_arguments_are_split(self):
        packet = {"actions": [{"action": "task", "tool": "read_profile", "arguments": {"user": ["accused"]}, "checks": []},
                              {"action": "task", "tool": "read_message", "arguments": {"object": ["m1", "m2"]}, "checks": []}]}
        out = agent_b.normalize(packet, {"task": {"tool": "", "arguments": {}, "checks": []}})["actions"]
        self.assertEqual([a["arguments"] for a in out], [{"user": "accused"}, {"object": "m1"}, {"object": "m2"}])

    def test_quote_not_in_evidence_is_rejected(self):
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), scripted(quote="你这种人去死吧"))
        self.assertIsNone(report["conclusion"])
        self.assertTrue(any(r["reason"] == "invalid_or_unverifiable_action" for r in report["rejections"]))
        self.assertEqual(agent_b.to_verdict({}, report)["decision"], "uncertain")

    def test_objects_outside_scope_cannot_be_chosen(self):
        case = rules.get_case(self.new_case()["id"])
        report = agent_b.investigate(case, scripted(bad_object=True))
        self.assertTrue(any(r["reason"] == "authorization_denied" for r in report["rejections"]))
        ids = {o["id"] for o in report["objects"].values()}
        self.assertIn(case["target_id"], ids)
        self.assertNotIn("P1004", ids)  # 与本案无关的帖子不在可选清单里

    def test_unknown_conclusion_and_planner_failure(self):
        case = rules.get_case(self.new_case()["id"])
        self.assertEqual(agent_b.to_verdict(case, agent_b.investigate(case, scripted(quote="", decision="unknown")))["decision"],
                         "uncertain")

        def broken(_ctx):
            raise RuntimeError("model down")
        report = agent_b.investigate(case, broken)
        self.assertEqual((report["stop_reason"], report["conclusion"]), ("planner_unavailable", None))

    def test_b_crash_is_recorded_and_case_unaffected(self):
        case = self.new_case()
        with patch.dict(os.environ, {"AGENT_B_SHADOW": "1"}), patch.object(agent_b, "investigate", side_effect=RuntimeError("boom")):
            rules.process(case["id"])
        row = db.one("SELECT * FROM agent_b_shadow WHERE case_id=?", (case["id"],))
        self.assertIn("boom", row["error"])
        self.assertEqual(rules.get_case(case["id"])["verdict"]["decision"], "violation")

    def test_fast_path_concludes_in_first_round(self):
        """开查前程序已读好原文、楼层、双方往来；证据够时第一轮就能下结论，不用提假设。"""
        seen = []

        def fast(ctx):
            seen.append(ctx)
            ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
            return {"actions": [{"action": "conclude", "decision": "violation", "rule": "R-HARASS", "reason": "原文直接贬低举报人",
                                 "hypotheses": [], "support": [ref], "counter": [],
                                 "quotes": [{"ref": ref, "quote": "你这种人也配玩摄影"}]}]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), fast)
        self.assertEqual(len(seen), 1)
        self.assertEqual({e["tool"] for e in seen[0]["evidence"].values()}, {"read_target", "read_thread", "read_interactions"})
        self.assertEqual((report["stop_reason"], report["conclusion"]["decision"], report["hypotheses"]),
                         ("concluded", "violation", []))

    def test_must_conclude_when_stuck(self):
        """模型一直重复提同一个假设：连续两轮没进展后只接受结论，不会因为“无进展”空手停掉。"""
        calls = []

        def stuck(ctx):
            calls.append(ctx)
            ref = next(iter(ctx["evidence"]))
            hyp = {"action": "hypothesis", "mechanism": "针对本人", "entities": [], "variables": ["accused", "reporter"],
                   "links": [["accused", "insults", "reporter"]], "covers": [], "cites": [], "members": []}
            done = {"action": "conclude", "decision": "unknown", "rule": "", "reason": "缺双方此前往来的记录", "hypotheses": [],
                    "support": [ref], "counter": [], "quotes": []}
            return {"actions": [hyp, done] if ctx.get("must_conclude") else [hyp]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), stuck)
        self.assertTrue(calls[-1].get("must_conclude"))
        self.assertEqual(set(calls[-1]["schemas"]), {"conclude"})
        self.assertEqual((report["stop_reason"], report["conclusion"]["decision"]), ("concluded", "unknown"))
        self.assertEqual(len(report["hypotheses"]), 1)  # 收尾轮里的假设被丢弃

    def test_last_rounds_accept_only_conclusions(self):
        rounds = []

        def endless(ctx):
            rounds.append(ctx["limits"]["remaining_rounds"])
            n = len(rounds)
            return {"actions": [{"action": "hypothesis", "mechanism": f"解释{n}", "entities": [], "variables": [f"a{n}", f"b{n}"],
                                 "links": [[f"a{n}", "rel", f"b{n}"]], "covers": [], "cites": [], "members": []}]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), endless)
        self.assertEqual(rounds[-2:], [1, 0])
        self.assertEqual(len(report["hypotheses"]), len(rounds) - 2)  # 最后两轮只收结论
        self.assertIsNone(report["conclusion"])

    def test_follow_up_suggestions_kept(self):
        def plan(ctx):
            ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
            return {"actions": [{"action": "conclude", "decision": "no_violation", "rule": "", "reason": "疑似借钱诈骗，现阶段不违规",
                                 "hypotheses": [], "support": [ref], "counter": [], "quotes": [],
                                 "follow_up": ["watch_accused", "warn_reporter", "ban_now"]}]}
        case = rules.get_case(self.new_case()["id"])
        report = agent_b.investigate(case, plan)
        self.assertEqual(report["conclusion"]["follow_up"], ("watch_accused", "warn_reporter"))  # 不认识的建议丢掉
        self.assertEqual(agent_b.to_verdict(case, report)["follow_up"], ["watch_accused", "warn_reporter"])

    @staticmethod
    def _hyp(text, rel):
        return {"action": "hypothesis", "mechanism": text, "entities": ["accused"], "variables": ["accused", "post"],
                "links": [["accused", rel, "post"]], "covers": [], "cites": [], "members": []}

    def _conclude(self, ctx, hypotheses=(), counter=(), quotes=(), decision="no_violation"):
        ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
        return {"action": "conclude", "decision": decision, "rule": "", "reason": "原文正常", "hypotheses": list(hypotheses),
                "support": [ref], "counter": list(counter), "quotes": list(quotes), "follow_up": []}

    def test_checks_must_distinguish_hypotheses(self):
        def plan(ctx):
            if not ctx["hypotheses"]:
                return {"actions": [self._hyp("侵权搬运", "copies"), self._hyp("合规转载", "credits"),
                                    {"action": "task", "tool": "read_target", "arguments": {}, "checks": [
                                        {"hypothesis": "H1", "signal": "found", "op": "eq", "expected": True, "explains": []},
                                        {"hypothesis": "H2", "signal": "found", "op": "eq", "expected": True, "explains": []}]}]}
            return {"actions": [self._conclude(ctx)]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), plan)
        self.assertTrue(any("do not distinguish" in r.get("detail", "") for r in report["rejections"]))
        self.assertFalse(report["tasks"])

    def test_rule_search_is_background_and_tool_name_action_is_read(self):
        topic = next(iter(agent_b.investigator.SCENARIOS))
        def plan(ctx):
            if not any(e["tool"] == "search_rules" for e in ctx["evidence"].values()):
                return {"actions": [self._hyp("威胁", "threatens"), self._hyp("玩笑", "jokes"),
                                    {"action": "search_rules", "topic": topic, "checks": [
                                        {"hypothesis": "H1", "signal": "matches", "op": "ge", "expected": 1, "explains": []},
                                        {"hypothesis": "H2", "signal": "matches", "op": "eq", "expected": 0, "explains": []}]}]}
            return {"actions": [self._conclude(ctx)]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), plan)
        self.assertEqual(report["conclusion"]["decision"], "no_violation")
        self.assertEqual([t["tool"] for t in report["tasks"]], ["search_rules"])
        self.assertEqual(report["tasks"][0]["checks"], ())  # 规则检索不算检验
        self.assertTrue(all(h["status"] == "untested" for h in report["hypotheses"]))

    def test_conclusion_must_acknowledge_contradicting_evidence(self):
        seen = []
        def plan(ctx):
            if not ctx["hypotheses"]:
                return {"actions": [self._hyp("内容已被删除", "deleted"), self._hyp("内容还在", "keeps"),
                                    {"action": "task", "tool": "read_target", "arguments": {}, "checks": [
                                        {"hypothesis": "H1", "signal": "found", "op": "eq", "expected": False, "explains": []},
                                        {"hypothesis": "H2", "signal": "found", "op": "eq", "expected": True, "explains": []}]}]}
            seen.append(1)
            ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
            if len(seen) == 1:
                return {"actions": [self._conclude(ctx, ["H1"])]}  # 依据被推翻的假设，却不承认反证
            if len(seen) == 2:
                return {"actions": [self._conclude(ctx, [])]}  # 做过检验却不写依据哪个假设
            return {"actions": [self._conclude(ctx, ["H1"], [ref])]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), plan)
        details = " ".join(r.get("detail", "") for r in report["rejections"])
        self.assertIn("contradicting evidence", details)
        self.assertIn("rests on", details)
        self.assertEqual(report["conclusion"]["hypotheses"], ("H1",))

    def test_bad_quote_does_not_block_no_violation(self):
        def plan(ctx):
            ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
            return {"actions": [self._conclude(ctx, quotes=[{"ref": ref, "quote": "原文里根本没有这句话"}])]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), plan)
        self.assertEqual(report["conclusion"]["decision"], "no_violation")
        self.assertEqual(report["conclusion"]["dropped_quotes"], 1)

    def test_yes_no_signal_compares_with_numbers(self):
        def plan(ctx):
            if not ctx["hypotheses"]:
                return {"actions": [self._hyp("内容还在", "keeps"), self._hyp("内容已被删除", "deleted"),
                                    {"action": "task", "tool": "read_target", "arguments": {}, "checks": [
                                        {"hypothesis": "H1", "signal": "found", "op": "ge", "expected": 1, "explains": []},
                                        {"hypothesis": "H2", "signal": "found", "op": "eq", "expected": 0, "explains": []}]}]}
            return {"actions": [self._conclude(ctx, ["H1"])]}
        report = agent_b.investigate(rules.get_case(self.new_case()["id"]), plan)
        status = {h["id"]: h["status"] for h in report["hypotheses"]}
        self.assertEqual(status, {"H1": "supported", "H2": "contradicted"})

    def test_admin_api(self):
        client = TestClient(app)
        res = client.get("/admin/api/agent-b/shadow", headers={"X-Admin-Token": "test-admin-token"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn("agree_rate", res.json()["stats"])


if __name__ == "__main__":
    unittest.main()
