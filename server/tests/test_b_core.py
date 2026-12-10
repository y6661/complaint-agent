"""B 调查内核（b_core）的测试：内核不依赖服务端，用一个内存里的假平台就能跑完一次调查。

运行：python -m tests.test_b_core
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

import b_core  # noqa: E402
from b_core import CaseInput  # noqa: E402


class FakeEvidence:
    """最小的证据插口：一条被举报评论 + 一条无关帖子。"""
    POSTS = {"p1": ("accused", "你这种人也配玩摄影"), "p2": ("other", "今天天气不错")}

    def __init__(self):
        self.calls = []

    def _obs(self, signals, text):
        return {"signals": {"found": True, **signals}, "excerpt": text}

    def objects(self):
        return [{"kind": "content", "id": oid, "author_role": role, "created_at": "2026-12-10 10:00:00",
                 "is_target": oid == "p1", "preview": text} for oid, (role, text) in self.POSTS.items()]

    def target(self):
        self.calls.append("target")
        return self._obs({"author_role": "accused", "edited": False, "hidden": False}, self.POSTS["p1"][1])

    def thread(self):
        self.calls.append("thread")
        return self._obs({"posts": 2, "accused_posts": 1}, "\n".join(t for _, t in self.POSTS.values()))

    def content(self, oid):
        return self._obs({"author_role": self.POSTS[oid][0], "edited": False, "hidden": False}, self.POSTS[oid][1])

    def edit_history(self, oid):
        return self._obs({"versions": 1}, self.POSTS[oid][1])

    def message(self, oid):
        raise PermissionError("no messages")

    def profile(self, role):
        return self._obs({"level": 1, "credibility": 100}, role)

    def violations(self, role):
        return self._obs({"prior_violations": 0}, "无")

    def interactions(self):
        self.calls.append("interactions")
        return self._obs({"comments": 0, "messages": 0, "accused_messages": 0}, "无往来")

    def user_contents(self, role):
        return self._obs({"posts": 1}, "")

    def similar(self, oid):
        return self._obs({"matches": 0, "earlier_by_other": False}, "")


class FakeRules:
    def rules(self):
        return {"R-HARASS": "人身攻击"}

    def topics(self):
        return {"harassment": "是否针对人"}

    def search(self, topic):
        return {"signals": {"found": True, "matches": 1}, "excerpt": "【R-HARASS】不得人身攻击"}

    def policy(self):
        return "- 测试口径。\n"


CASE = CaseInput(case_no="T1", platform="fake", scenario="harassment", target_kind="content",
                 reporter="alice", accused="bob", claim="他骂我")


def fast(seen):
    def plan(ctx):
        seen.append(ctx)
        ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
        return {"actions": [{"action": "conclude", "decision": "violation", "rule": "R-HARASS", "reason": "原文贬低举报人",
                             "hypotheses": [], "support": [ref], "counter": [],
                             "quotes": [{"ref": ref, "quote": "你这种人也配玩摄影"}]}]}
    return plan


class BCoreTests(unittest.TestCase):
    def test_runs_without_server(self):
        seen, ev = [], FakeEvidence()
        report = b_core.investigate(CASE, evidence=ev, rules=FakeRules(), planner=fast(seen))
        self.assertEqual((report["stop_reason"], report["conclusion"]["decision"]), ("concluded", "violation"))
        self.assertEqual(ev.calls, ["target", "thread", "interactions"])  # 预读：原文、楼层、双方往来
        self.assertEqual(seen[0]["case"]["target"]["object"], "c1")
        self.assertEqual(seen[0]["case"]["rules"], {"R-HARASS": "人身攻击"})
        self.assertEqual(set(report["objects"]), {"c1", "c2"})
        self.assertFalse(any(m.startswith("app") for m in sys.modules), "内核不应 import 服务端代码")

    def test_unplugged_knowledge_has_no_tool(self):
        seen = []
        b_core.investigate(CASE, evidence=FakeEvidence(), rules=FakeRules(), planner=fast(seen))
        names = {t["name"] for t in seen[0]["tools"]}
        self.assertIn("search_rules", names)
        self.assertFalse(names & {"find_precedents", "search_platform_cases"})

    def test_quote_must_be_verbatim(self):
        def lying(ctx):
            ref = next(r for r, e in ctx["evidence"].items() if e["tool"] == "read_target")
            return {"actions": [{"action": "conclude", "decision": "violation", "rule": "R-HARASS", "reason": "x",
                                 "hypotheses": [], "support": [ref], "counter": [],
                                 "quotes": [{"ref": ref, "quote": "我要打死你"}]}]}
        report = b_core.investigate(CASE, evidence=FakeEvidence(), rules=FakeRules(), planner=lying)
        self.assertNotEqual((report.get("conclusion") or {}).get("decision"), "violation")

    def test_prompt(self):
        p = b_core.system_prompt("测试社区", FakeRules().policy())
        self.assertIn("「测试社区」", p)
        self.assertIn("- 测试口径。", p)
        with self.assertRaises(ValueError):
            b_core.system_prompt("x", "口径里有 {花括号}")


if __name__ == "__main__":
    unittest.main()
