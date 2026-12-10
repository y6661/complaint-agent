"""V2.4：B 决定案件去向（AGENT_PRIMARY=b）+ 判例库。不调用真实模型，用脚本化的规划函数代替。

运行：python -m tests.test_agent_b_primary
"""
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["LLM_API_KEY"] = "fake"
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ.pop("AGENT_B_SHADOW", None)

from app import agent_b, db, investigator, rules, vectors  # noqa: E402
from app.main import app  # noqa: E402,F401

A_CALLS = []


def fake_a(case, *_):
    A_CALLS.append(case["no"])
    return {"decision": "uncertain", "confidence": 0.5, "evidence": [], "summary": "A", "reasoning": "A 的意见",
            "scenario": "harassment", "trace": [{"tool": "get_content", "args": {"id": case["target_id"]}}]}


def fast(decision, quote="", seen=None):
    """第一轮直接下结论；seen 记录模型第一轮看到的证据（检查判例是否被预读）。"""
    def plan(ctx):
        if seen is not None:
            seen.append({ref: e["tool"] for ref, e in ctx["evidence"].items()})
        target = next(ref for ref, e in ctx["evidence"].items() if e["tool"] == "read_target")
        return {"actions": [{"action": "conclude", "decision": decision, "rule": "R-HARASS" if decision == "violation" else "",
                             "reason": "看原文判断", "hypotheses": [], "support": [target], "counter": [],
                             "quotes": [{"ref": target, "quote": quote}] if quote else []}]}
    return plan


class Primary(unittest.TestCase):
    N = 0

    @classmethod
    def setUpClass(cls):
        cls.real_a = investigator.investigate
        investigator.investigate = fake_a

    @classmethod
    def tearDownClass(cls):
        investigator.investigate = cls.real_a
        agent_b.PLANNER = None
        os.environ.pop("AGENT_PRIMARY", None)

    def setUp(self):
        os.environ["AGENT_PRIMARY"] = "b"
        A_CALLS.clear()

    def new_case(self, text=None):
        Primary.N += 1
        cid = f"C47{Primary.N:02d}"
        db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (cid, "comment", "P1001", "baozao_laoge", "摄影", "",
              text or f"拍的什么垃圾，你这种人也配玩摄影？第{Primary.N}次说你。", db.now()))
        return rules.create_case("lu_xiaolu", None, cid, "他在我帖子下骂我", None, "harassment")

    def test_default_is_a(self):
        os.environ.pop("AGENT_PRIMARY", None)
        self.assertEqual(agent_b.primary(), "a")
        case = self.new_case()
        rules.process(case["id"])
        self.assertEqual(len(A_CALLS), 1)
        self.assertEqual(rules.get_case(case["id"])["verdict"]["agent"], "A")

    def test_b_decides_violation_goes_through_same_checks(self):
        agent_b.PLANNER = fast("violation", "你这种人也配玩摄影")
        case = self.new_case()
        rules.process(case["id"])
        c = rules.get_case(case["id"])
        self.assertEqual(A_CALLS, [])                          # A 没有被调用
        self.assertEqual(c["verdict"]["agent"], "B")
        self.assertEqual(c["verdict"]["decision"], "violation")
        self.assertEqual(c["verdict"]["rule_id"], "R-HARASS")
        self.assertTrue(c["verification"]["passed"], c["verification"])
        self.assertNotEqual(c["status"], "executed")           # 处罚候选仍要人工确认（默认模式）
        acts = [r["action"] for r in db.q("SELECT action FROM audit WHERE case_id=?", (case["id"],))]
        self.assertIn("研判意见（B 调查）", acts)
        row = db.one("SELECT * FROM agent_b_shadow WHERE case_id=?", (case["id"],))
        self.assertEqual(row["b_decision"], "violation")       # B 的完整报告留档备查

    def test_b_clean_no_violation_can_be_dismissed(self):
        agent_b.PLANNER = fast("no_violation")
        case = self.new_case("今天的光线真好，拍了几张。")
        rules.process(case["id"])
        c = rules.get_case(case["id"])
        self.assertEqual(c["verdict"]["decision"], "no_violation")
        self.assertEqual(c["verdict"]["confidence"], 0.9)
        self.assertIn(c["status"], ("dismissed", "pending_review"))  # 去向由复核闸门决定，和 A 一样

    def test_b_unknown_goes_to_human(self):
        agent_b.PLANNER = fast("unknown")
        case = self.new_case()
        rules.process(case["id"])
        self.assertEqual(rules.get_case(case["id"])["status"], "pending_review")

    def test_b_failure_falls_back_to_a(self):
        def boom(ctx):
            raise RuntimeError("model down")
        real = agent_b.investigate
        agent_b.investigate = lambda case, planner=None: (_ for _ in ()).throw(RuntimeError("model down"))
        try:
            case = self.new_case()
            rules.process(case["id"])
        finally:
            agent_b.investigate = real
        self.assertEqual(len(A_CALLS), 1)
        c = rules.get_case(case["id"])
        self.assertEqual(c["verdict"]["agent"], "A")
        acts = [r["action"] for r in db.q("SELECT action FROM audit WHERE case_id=?", (case["id"],))]
        self.assertIn("B 调查失败，改由 A 研判", acts)

    def test_precedents_are_prefetched_and_exclude_own_case(self):
        self.assertFalse(agent_b.precedents_available({"platform_id": "pp_empty"}))
        vectors.add("violation", "你这种人也配玩摄影？滚出这个圈子", ref="prec-1", label="violation", rule_id="R-HARASS",
                    data_source="imported", meta={"reason": "针对本人的贬低"})
        vectors.add("normal", "这张照片构图一般，曝光过度了", ref="prec-2", label="no_violation", data_source="imported")
        vectors.add("violation", "你这种人也配玩摄影 合成数据", ref="prec-3", label="violation", data_source="synthetic")
        seen = []
        agent_b.PLANNER = fast("violation", "你这种人也配玩摄影", seen=seen)
        case = self.new_case()
        rows = agent_b.precedents(rules.get_case(case["id"]))
        self.assertTrue(rows)
        self.assertEqual(rows[0]["ref"], "prec-1")
        self.assertEqual(rows[0]["reason"], "针对本人的贬低")
        self.assertNotIn("prec-3", [r["ref"] for r in rows])  # 合成数据不当判例
        rules.process(case["id"])
        self.assertIn("find_precedents", seen[0].values())     # 第一轮之前程序已读好判例
        report = agent_b.investigate(rules.get_case(case["id"]), planner=fast("violation", "你这种人也配玩摄影"))
        ex = next(e for e in report["evidence"].values() if e["tool"] == "find_precedents")
        self.assertIn("人工结论：违规", str(ex))
        # 本案自己定案入库后，不会被当成自己的判例
        vectors.add("violation", rules._content_texts(rules.get_case(case["id"]))[0], ref=f"case-{case['id']}",
                    label="violation", data_source="staff_decided", source_case=case["id"])
        self.assertNotIn(case["id"], [r["source_case"] for r in agent_b.precedents(rules.get_case(case["id"]))])


if __name__ == "__main__":
    unittest.main()
