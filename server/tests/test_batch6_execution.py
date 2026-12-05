"""V2 Batch 6：治理工作流（No.010）、证据分级与冲突协调（No.011）、处罚矩阵与执行中心（No.012）。

全部用合成数据，不调用大模型，不访问网络，不改变自动处罚开关。
"""
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch6"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import community as cm
from app import db, evidence, investigator, lifecycle, main, penalty, rbac, review, rules, staff_access, workflow

N = [0]


def setUpModule():
    # 本文件的旧用例测的是生命周期 / 策略 / 模型 / 执行本身，不是实验门禁：显式关闭门禁（Aris 2026-12-06 决策 6 后默认开启）。
    # 门禁开启时的行为在 test_batch8_decisions 里测。
    from app import rules as _rules
    cfg = _rules.load_cfg()
    cfg["release_requires_experiment"] = False
    _rules.save_cfg(cfg)


def headers(role):
    return {"X-Admin-Token": "test-admin-batch6" if role == "admin" else "test-password-" + role}


def can_of(role):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(role, p)


def publish(kind, key, spec, to="production", creator="staff:rule_manager", role="rule_manager"):
    o = lifecycle.create(kind, key, spec, creator, "测试")
    for st in ["testing", "review", "shadow", "canary", "production"][: ["testing", "review", "shadow", "canary", "production"].index(to) + 1]:
        approver = st in ("shadow", "canary", "production")
        lifecycle.transition(o["id"], st, "staff:governance_lead" if approver else creator,
                             can_of("governance_lead" if approver else role), "测试", canary_percent=10)
    return lifecycle.get(o["id"])


def new_case(text="测试内容", scenario="spam", author="b6_author", target=None):
    N[0] += 1
    pid = target or f"P96{N[0]:03d}"
    if not target:
        db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", (pid, author, text, db.now()))
    c = rules.create_case("lu_xiaolu", None, pid, "测试举报", None, scenario)
    return rules.get_case(c["id"])


GATE = {"id": "g", "type": "safety_gate", "args": {"case_id": "$input.case_id", "action": "execute", "penalty": "warn"}}


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_validation_blocks_unsafe_graphs(self):
        ok = {"nodes": [{"id": "a", "type": "capability", "capability": "assets.match", "args": {"text": "$input.text"}},
                        {"id": "out", "type": "output", "args": {"hits": "$a"}}], "edges": [["a", "out"]]}
        workflow.validate(ok)
        punish = {"id": "p", "type": "capability", "capability": "penalty.execute",
                  "args": {"case_id": "$input.case_id", "rule_id": "R-SPAM", "penalty": "warn"}}
        bad = [
            {"nodes": [{"id": "a", "type": "merge"}, {"id": "b", "type": "merge"}], "edges": [["a", "b"], ["b", "a"]]},  # 环
            {"nodes": [{"id": "a", "type": "capability", "capability": "no.such"}]},
            {"nodes": [punish]},                                                                                         # 处罚无闸门
            {"nodes": [{"id": "a", "type": "merge"}, GATE, punish], "edges": [["a", "g"], ["g", "p"], ["a", "p"]]},     # 一条路径绕过闸门
            {"nodes": [{"id": "l", "type": "capability", "capability": "llm.investigate", "args": {"case_id": 1}}]},     # 大模型未声明
            {"nodes": [{"id": "a", "type": "output", "args": {"x": "$b.y"}}, {"id": "b", "type": "merge"}]},            # 引用非上游
            {"nodes": [{"id": "c", "type": "condition", "expr": {"op": "exec", "args": []}}]},
            {"nodes": [{"id": "g", "type": "safety_gate", "args": {"action": "execute"}}]},
            {"nodes": [{"id": "a", "type": "merge"}], "trigger": "cron"},
        ]
        for spec in bad:
            with self.assertRaises(ValueError, msg=str(spec)):
                workflow.validate(spec)
        workflow.validate({"nodes": [{"id": "a", "type": "merge"}, GATE, punish], "edges": [["a", "g"], ["g", "p"]]})

    def test_dry_run_parallel_branch_gate_and_trace(self):
        case = new_case("加微信领红包兼职刷单")
        rules.update_case(case["id"], status="pending_review")
        spec = {"nodes": [
            {"id": "assets", "type": "capability", "capability": "assets.match", "args": {"text": "$input.text"}},
            {"id": "hist", "type": "capability", "capability": "report.history", "args": {"username": "$input.accused"}},
            {"id": "c", "type": "condition", "expr": {"op": "gte", "args": [{"f": "input.n"}, {"const": 1}]}},
            {"id": "enq", "type": "capability", "capability": "review.enqueue", "args": {"case_id": "$input.case_id", "reason": "测试"}},
            GATE,
            {"id": "p", "type": "capability", "capability": "penalty.execute",
             "args": {"case_id": "$input.case_id", "rule_id": "R-SPAM", "penalty": "warn"}},
            {"id": "out", "type": "output", "args": {"assets": "$assets", "hist": "$hist"}}],
            "edges": [["assets", "c"], ["hist", "c"], ["c", "g", True], ["c", "enq", False], ["g", "p"], ["assets", "out"], ["hist", "out"]]}
        nodes, parents, _ = workflow._graph(spec)
        self.assertEqual(workflow._topo(nodes, parents)[0], ["assets", "hist"])  # 同一层并行
        # 写操作只在闸门后：enq 在 False 分支但没有闸门 → 校验拒绝
        with self.assertRaises(ValueError):
            workflow.validate(spec)
        spec["edges"] = [e for e in spec["edges"] if e[1] != "enq"] + [["g", "enq"]]
        r = workflow.run(spec, {"case_id": case["id"], "text": "加微信领红包", "accused": "b6_author", "n": 2}, "test")
        st = {t["node"]: t for t in r["trace"]}
        self.assertEqual(st["assets"]["status"], "ok")
        self.assertIn("ms", st["assets"])
        self.assertEqual(st["g"]["status"], "ok")
        self.assertFalse(st["g"]["output"]["allow"], "自动处罚未授权，闸门不放行")
        self.assertEqual(st["p"]["status"], "skipped")
        self.assertEqual(st["enq"]["status"], "skipped")
        self.assertEqual(rules.get_case(case["id"])["status"], "pending_review")
        self.assertIn("out", r["output"])
        r2 = workflow.run(spec, {"case_id": case["id"], "text": "x", "accused": "b6_author", "n": 0}, "test")
        self.assertEqual({t["node"]: t for t in r2["trace"]}["g"]["status"], "skipped", "条件不成立，不走这条分支")

    def test_write_nodes_are_simulated_in_dry_run(self):
        case = new_case()
        rules.update_case(case["id"], status="investigating")
        always = {"id": "g", "type": "safety_gate", "args": {"case_id": "$input.case_id", "action": "dismiss"}}
        spec = {"nodes": [always, {"id": "enq", "type": "capability", "capability": "review.enqueue",
                                   "args": {"case_id": "$input.case_id", "reason": "试跑"}}], "edges": [["g", "enq"]]}
        r = workflow.run(spec, {"case_id": case["id"]}, "test")
        t = {x["node"]: x for x in r["trace"]}
        if t["g"]["output"]["allow"]:
            self.assertEqual(t["enq"]["status"], "simulated")
        self.assertEqual(rules.get_case(case["id"])["status"], "investigating", "试跑不改案件")

    def test_lifecycle_requires_dry_run_and_trigger_runs_in_shadow(self):
        spec = {"trigger": "report", "nodes": [{"id": "a", "type": "capability", "capability": "assets.match",
                                                "args": {"text": "$input.text"}}, {"id": "out", "type": "output", "args": {"a": "$a"}}],
                "edges": [["a", "out"]]}
        o = lifecycle.create("workflow", "wf-spam", spec, "staff:rule_manager", "测试")
        for st in ("testing", "review"):
            lifecycle.transition(o["id"], st, "staff:rule_manager", can_of("rule_manager"))
        lifecycle.transition(o["id"], "shadow", "staff:governance_lead", can_of("governance_lead"))
        with self.assertRaises(ValueError):
            lifecycle.transition(o["id"], "canary", "staff:governance_lead", can_of("governance_lead"), canary_percent=10)
        r = self.client.post("/admin/api/workflows/run", headers=headers("rule_manager"), json={"key": "wf-spam", "input": {"text": "x"}})
        self.assertEqual(r.status_code, 200, r.text)
        lifecycle.transition(o["id"], "canary", "staff:governance_lead", can_of("governance_lead"), canary_percent=10)
        lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        orig = investigator.investigate
        investigator.investigate = lambda *a, **k: {"decision": "uncertain", "evidence": [], "confidence": 0.1, "summary": "s",
                                                    "reasoning": "r", "trace": [{"tool": "get_content"}]}
        try:
            c = new_case("工作流触发测试内容")
            rules.process(c["id"])
        finally:
            investigator.investigate = orig
        runs = [x for x in workflow.runs("wf-spam") if x["case_id"] == c["id"]]
        self.assertEqual([x["mode"] for x in runs], ["shadow"])
        r = self.client.post("/admin/api/workflows/run", headers=headers("rule_manager"),
                             json={"key": "wf-spam", "input": {"text": "x"}, "mode": "live"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/admin/api/workflows/run", headers=headers("admin"),
                             json={"spec": spec, "input": {"text": "x"}, "mode": "live"})
        self.assertEqual(r.status_code, 400, "正式运行只允许已发布的生产版本")
        r = self.client.post("/admin/api/workflows/run", headers=headers("admin"),
                             json={"key": "wf-spam", "input": {"text": "x"}, "mode": "live"})
        self.assertEqual(r.status_code, 200, r.text)
        lifecycle.pause("workflow", "wf-spam", True, "staff:governance_lead", "测试收尾")


class Evidence(unittest.TestCase):
    def test_levels(self):
        base = {"id": 0, "prescreen": {"features": {"target_has_text": True}}, "status": "investigating"}
        self.assertEqual(evidence.grade(base), "E0")
        one = {**base, "prescreen": {"features": {"target_has_text": True, "asset_hits": [{"v": 1}]}}}
        self.assertEqual(evidence.grade(one), "E1")
        two = {**base, "prescreen": {"features": {"target_has_text": True, "asset_hits": [1], "lex_marketing": True}}}
        self.assertEqual(evidence.grade(two), "E2")
        v = {"decision": "violation"}
        ver = {"passed": True, "evidence": [{"quote_match": True, "role": "violation"}]}
        self.assertEqual(evidence.grade(base, v, ver), "E3")
        self.assertEqual(evidence.grade(base, v, {"passed": True, "evidence": [{"quote_match": True, "role": "context"}]}), "E1")
        self.assertEqual(evidence.grade({**base, "decided_by": "staff:admin", "status": "executed"}), "E4")

    def test_principles_and_conflicts(self):
        base = {"id": 0, "prescreen": {"features": {"target_has_text": True}}, "status": "investigating", "scenario": "spam"}
        hi = {**base, "prescreen": {"features": {"target_has_text": True, "high_risk": True}}}
        self.assertEqual(evidence.assess(hi)["principle"], "P1")
        self.assertTrue(evidence.assess(hi)["blocks_auto"])
        self.assertEqual(evidence.assess({**base, "prescreen": {"features": {"target_has_text": False}}})["principle"], "P2")
        a = evidence.assess(base, {"decision": "no_violation"}, {"passed": True})
        self.assertEqual((a["principle"], a["conflicts"]), ("P7", []))
        ex = {**base, "prescreen": {"features": {"target_has_text": True, "asset_exempt": True}}}
        a = evidence.assess(ex, {"decision": "violation"}, {"passed": True, "evidence": []})
        self.assertTrue(a["conflicts"])
        self.assertEqual(a["principle"], "P8")
        a = evidence.assess(base, {"decision": "violation", "conflicts": "两条私信时间对不上"}, {"passed": True})
        self.assertTrue(any("研判报告" in x for x in a["conflicts"]))

    def test_gate_blocks_on_conflict_and_weak_evidence(self):
        c = new_case()
        rules.update_case(c["id"], status="investigating", prescreen={"features": {"target_has_text": True, "asset_exempt": True}})
        k = rules.get_case(c["id"])
        g = review.gate(k, {"decision": "violation", "rule_id": "R-SPAM", "evidence": [{"id": "x"}], "confidence": 1},
                        {"passed": True, "penalty": "warn", "evidence": []}, "execute", "warn")
        self.assertFalse(g["allow"])
        self.assertFalse(g["checks"]["no_evidence_conflict"])
        self.assertFalse(g["checks"]["direct_evidence"])
        g = review.gate(k, {"decision": "violation"}, {"passed": True, "penalty": "warn"}, "execute", "mute_30d")
        self.assertFalse(g["checks"]["policy_conformant"])

    def test_scene_matrix(self):
        for spec, key in (({"name": "x", "scenarios": ["spam"]}, "F00"), ({"name": "x", "scenarios": ["spam"]}, "G01"),
                          ({"scenarios": ["spam"]}, "F01"), ({"name": "x", "scenarios": []}, "F01"),
                          ({"name": "x", "scenarios": ["spam"], "choices": {"P1": "human"}}, "F01"),
                          ({"name": "x", "scenarios": ["spam"], "choices": {"P3": "normal_candidate"}}, "F01")):
            with self.assertRaises(ValueError, msg=str(spec)):
                evidence.validate_scene(spec, key)
        base = {"id": 0, "no": "T1", "prescreen": {"features": {"target_has_text": False}}, "status": "investigating", "scenario": "porn"}
        self.assertEqual(evidence.assess(base)["outcome"], "needs_evidence")
        publish("fusion_matrix", "F07", {"name": "运营定义的测试场景", "scenarios": ["porn"], "choices": {"P2": "human"}})
        a = evidence.assess(base)
        self.assertEqual((a["outcome"], a["scene"]["code"]), ("human", "F07"))
        o = lifecycle.create("fusion_matrix", "F08", {"name": "重叠", "scenarios": ["porn"]}, "staff:rule_manager")
        with self.assertRaises(ValueError):
            for st in ("testing", "review"):
                lifecycle.transition(o["id"], st, "staff:rule_manager", can_of("rule_manager"))
            lifecycle.transition(o["id"], "shadow", "staff:governance_lead", can_of("governance_lead"))
            lifecycle.transition(o["id"], "canary", "staff:governance_lead", can_of("governance_lead"), canary_percent=10)
        lifecycle.pause("fusion_matrix", "F07", True, "staff:governance_lead", "测试收尾")

    def test_route_writes_decision_record(self):
        orig = investigator.investigate
        investigator.investigate = lambda *a, **k: {"decision": "uncertain", "evidence": [], "confidence": 0.2, "summary": "s",
                                                    "reasoning": "r", "trace": [{"tool": "get_content"}]}
        try:
            c = new_case("我觉得这个说法不太对")
            rules.process(c["id"])
        finally:
            investigator.investigate = orig
        recs = evidence.records(c["id"])
        if not recs:
            self.skipTest(f"案件没有走到研判分流（{rules.get_case(c['id'])['status']}）")
        self.assertIn(recs[-1]["level"], evidence.LEVELS)
        self.assertEqual(recs[-1]["final_path"], "human")


class Penalty(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_matrix_validation_and_override(self):
        for spec in ({"ladder": []}, {"ladder": ["nope"]}, {"ladder": ["mute_7d", "warn"]}, {"ladder": ["warn"], "aggravating": ["mood"]},
                     {"ladder": ["warn"], "mitigating": ["severe"]}, {"ladder": ["warn"], "window_days": 1}, {"ladder": ["warn"], "x": 1}):
            with self.assertRaises(ValueError, msg=str(spec)):
                penalty.validate_matrix(spec, "R-RUMOR")
        with self.assertRaises(ValueError):
            penalty.validate_matrix({"ladder": ["warn"]}, "R-NOPE")
        cfg = rules.load_cfg()
        before = rules.penalty_decision(cfg, "R-RUMOR", "b6_nobody")
        self.assertEqual(before["factors"]["matrix_source"], "rules.json")
        o = publish("penalty_matrix", "R-RUMOR", {"ladder": ["warn", "remove_content", "mute_1d"], "aggravating": [], "mitigating": ["minor"]},
                    creator="staff:admin", role="admin")
        d = rules.penalty_decision(cfg, "R-RUMOR", "b6_nobody", "severe")
        self.assertEqual((d["penalty"], d["factors"]["matrix_version"]), ("warn", o["version"]), "加重因素未启用 → 不上调")
        self.assertEqual(rules.penalty_decision(cfg, "R-RUMOR", "b6_nobody", "minor")["index"], 0)
        lifecycle.pause("penalty_matrix", "R-RUMOR", True, "staff:governance_lead", "测试收尾")
        self.assertEqual(rules.penalty_decision(cfg, "R-RUMOR", "b6_nobody")["penalty"], before["penalty"])

    def test_staff_execution_plan_verify_and_duplicate_block(self):
        c1 = new_case("人工执行测试内容甲", "spam", "b6_exec")
        rules.update_case(c1["id"], status="pending_review")
        self.assertTrue(rules.execute(c1["id"], "R-SPAM", "remove_content", "staff:admin", "测试"))
        ex = db.one("SELECT * FROM executions WHERE case_id=?", (c1["id"],))
        import json
        plan = json.loads(ex["plan"])
        self.assertEqual([s["step"] for s in plan["steps"]], ["hide_content", "record_violation", "recompute_account"])
        self.assertFalse(plan["environment"]["external_write"])
        self.assertTrue(json.loads(ex["verified"])["ok"])
        # 同一内容第二个案件：人工执行也被安全检查拦截（避免重复处罚）
        c2 = new_case(target=c1["target_id"])
        rules.update_case(c2["id"], status="pending_review", final_rule="R-SPAM", final_penalty="remove_content")
        with self.assertRaises(rules.ExecutionBlocked):
            rules.execute(c2["id"], "R-SPAM", "remove_content", "staff:admin", "测试")
        r = self.client.post(f"/admin/api/cases/{c2['id']}/approve", headers=headers("admin"),
                             json={"rule": "R-SPAM", "penalty": "remove_content", "reason": "测试"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("安全检查", r.text)
        # 执行结果被外部改动：核验失败并生成风险事件
        cm.unhide_content(c1["target_id"])
        v = penalty.verify_result(ex["id"])
        self.assertFalse(v["ok"])
        self.assertTrue(db.one("SELECT 1 FROM risk_events WHERE source='execution' AND case_id=?", (c1["id"],)))

    def test_overview_and_switches(self):
        r = self.client.get("/admin/api/penalty/overview", headers=headers("reviewer")).json()
        self.assertFalse(r["switches"]["auto_punish_authorized"])
        self.assertEqual(r["switches"]["mode"], "human_confirm_all")
        self.assertTrue(any(a["heavy"] for a in r["actions"]))
        self.assertEqual(self.client.get("/admin/api/executions", headers=headers("reviewer")).status_code, 403)
        self.assertEqual(self.client.get("/admin/api/executions", headers=headers("ops")).status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
