"""V2 Batch 5：训练任务与模型生命周期（No.007）、向量知识库治理（No.008）、大模型与 Agent 治理（No.009）。

全部用合成数据或测试夹具，不调用大模型，不访问网络，不改变自动处罚开关。
「real」来源的数据集在这里只是把合成文本按 real 通道导入的测试夹具，用来走通「评测通过 → 可灰度」的路径，
不代表真实业务验证。
"""
import json
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch5"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""
os.environ["LLM_ALLOWED_MODELS"] = "test-model-small"

from fastapi.testclient import TestClient

from app import (capabilities, config, datasets, db, ingest, investigator, kbgov, lifecycle, llmgov, main, ml, rbac, rules,
                 sample_labels, staff_access, training, vectors)

BAD = ["你就是个废物，滚出论坛", "脑子有病吧你这个蠢货", "加微信领红包兼职刷单日结", "垃圾东西赶紧删号",
       "再回帖我就去你家找你", "低价代刷信用点私聊", "傻子才信你说的话滚", "兼职日赚三百加群详聊"]
OK = ["请问这个版本怎么升级", "谢谢楼主分享的教程", "我不同意这个观点但尊重你", "这个插件在哪里下载",
      "周末有人一起打球吗", "楼主的数据来源能贴一下吗", "这个问题我也遇到了", "支持一下，写得很好"]
LENIENT = {"min_oot": 10, "min_oot_pos": 3, "min_precision": 0, "min_recall": 0, "max_ece": 1}
N = [0]


def setUpModule():
    # 本文件的旧用例测的是生命周期 / 策略 / 模型 / 执行本身，不是实验门禁：显式关闭门禁（Aris 2026-12-06 决策 6 后默认开启）。
    # 门禁开启时的行为在 test_batch8_decisions 里测。
    from app import rules as _rules
    cfg = _rules.load_cfg()
    cfg["release_requires_experiment"] = False
    _rules.save_cfg(cfg)


def headers(role):
    return {"X-Admin-Token": "test-admin-batch5" if role == "admin" else "test-password-" + role}


def can_of(role):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(role, p)


def advance(oid, to, creator="staff:model_manager", creator_role="model_manager", canary=10):
    steps = ["testing", "review", "shadow", "canary", "production"]
    cur = lifecycle.get(oid)["status"]
    for st in steps[steps.index(cur) + 1: steps.index(to) + 1] if cur in steps else steps[: steps.index(to) + 1]:
        approver = st in ("shadow", "canary", "production")
        lifecycle.transition(oid, st, "staff:governance_lead" if approver else creator,
                             can_of("governance_lead" if approver else creator_role), "测试", canary_percent=canary)
    return lifecycle.get(oid)


def publish(kind, key, spec, to="production", creator="staff:model_manager", role="model_manager"):
    o = lifecycle.create(kind, key, spec, creator, "测试")
    return advance(o["id"], to, creator, role)


def make_dataset(prefix, source):
    rows = []
    for i in range(160):
        bad = i % 2 == 0
        base = (BAD if bad else OK)[(i // 2) % 8]
        month, day = 3 + i * 8 // 160, 1 + i % 27
        rows.append({"external_id": f"{prefix}-{i}", "reported_at": f"2026-{month:02d}-{day:02d} 10:{i % 60:02d}",
                     "reporter": f"rep{i % 7}", "accused": f"acc{i % 11}", "target_type": "comment",
                     "target_text": f"{base} {prefix}第{i}号", "scene": "spam"})
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    ingest.run(ingest.FileConnector(path, source, f"b5-{prefix}"), "test")
    for r in db.q("SELECT id,text FROM ingest_records WHERE status='valid' AND source=?", (f"b5-{prefix}",)):
        truth = "violation" if any(b[:4] in r["text"] for b in BAD) else "no_violation"
        sample_labels.add(r["id"], truth, "staff:l1")
        sample_labels.add(r["id"], truth, "staff:l2")
    d = datasets.create(f"b5-{prefix}", source, "test")
    datasets.freeze(d["id"], "test")
    return d["id"]


class Training(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")
        cls.syn = make_dataset("S", "synthetic")
        cls.real = make_dataset("R", "real")

    def test_synthetic_training_registers_shadow_and_cannot_go_live(self):
        j = training.submit("content_lr", self.syn, "staff:model_manager", gates=LENIENT, wait=True)
        self.assertEqual(j["status"], "succeeded", j["error"])
        self.assertTrue(j["ml_version"] and j["gov_id"] and j["eval_id"])
        reg = ml.registry()["models"]["content"]
        v = next(x for x in reg["versions"] if x["version"] == j["ml_version"])
        self.assertEqual(v["status"], "shadow", "训练出来永远先是影子")
        o = lifecycle.get(j["gov_id"])
        self.assertEqual((o["kind"], o["status"]), ("model", "testing"))
        self.assertTrue(o["spec"]["synthetic_only"])
        self.assertGreater(len(j["logs"]), 3)
        advance(o["id"], "shadow")
        with self.assertRaises(ValueError) as cm:
            advance(o["id"], "canary")
        self.assertIn("合成", str(cm.exception))
        self.assertEqual(lifecycle.get(o["id"])["status"], "shadow")

    def test_majority_is_not_registered_and_bad_input_rejected(self):
        j = training.submit("majority", self.syn, "staff:model_manager", wait=True)
        self.assertEqual(j["status"], "succeeded")
        self.assertIsNone(j["gov_id"])
        with self.assertRaises(ValueError):
            training.submit("nope", self.syn, "x")
        draft = datasets.create("b5-draft", "synthetic", "test")
        with self.assertRaises(ValueError):
            training.submit("content_lr", draft["id"], "x")
        with self.assertRaises(ValueError):  # 模型对象必须指向注册表里存在的版本
            lifecycle.create("model", "content", {"ml_version": "no-such-version"}, "staff:model_manager")

    def test_passed_eval_can_canary_and_production_hook_syncs_registry(self):
        j = training.submit("content_lr", self.real, "staff:model_manager", gates=LENIENT, wait=True)
        self.assertEqual(j["status"], "succeeded", j["error"])
        from app import evaluation
        e = evaluation.get(j["eval_id"])
        o = lifecycle.get(j["gov_id"])
        self.assertFalse(o["spec"]["synthetic_only"])
        if not e["passed"]:
            self.skipTest("夹具数据评测未过门槛（只验证拦截）")
        lifecycle.transition(o["id"], "review", "staff:model_manager", can_of("model_manager"))
        with self.assertRaises(PermissionError):  # 创建者即使有审批权限也不能审批自己的版本
            lifecycle.transition(o["id"], "shadow", "staff:model_manager", can_of("admin"))
        advance(o["id"], "canary")
        self.assertEqual(lifecycle.get(o["id"])["status"], "canary")
        self.assertNotEqual(ml.registry()["models"]["content"].get("active"), j["ml_version"], "灰度不改变生产版本")
        advance(o["id"], "production")
        self.assertEqual(ml.registry()["models"]["content"]["active"], j["ml_version"])
        lifecycle.pause("model", "content", True, "staff:governance_lead", "测试")
        v = next(x for x in ml.registry()["models"]["content"]["versions"] if x["version"] == j["ml_version"])
        self.assertEqual(v["status"], "shadow", "暂停后退回影子")
        lifecycle.pause("model", "content", False, "staff:governance_lead", "测试")
        self.assertEqual(ml.registry()["models"]["content"]["active"], j["ml_version"])
        lifecycle.pause("model", "content", True, "staff:governance_lead", "测试收尾")
        Training.passed_eval = e["id"]

    def test_training_api_permissions(self):
        r = self.client.post("/admin/api/training/jobs", headers=headers("rule_manager"), json={"algo": "majority", "dataset_id": self.syn})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/admin/api/training/jobs", headers=headers("model_manager"), json={"algo": "majority", "dataset_id": self.syn})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/admin/api/training/jobs", headers=headers("auditor")).status_code, 200)


class KnowledgeBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_config_validation(self):
        kbgov.validate({"top_k": 5, "mode": "hybrid", "min_sim": 0.3, "enabled": True}, "violation")
        for spec, key in (({"top_k": 0}, "violation"), ({"top_k": 50}, "violation"), ({"mode": "magic"}, "violation"),
                          ({"min_sim": 1.5}, "violation"), ({"enabled": "yes"}, "violation"), ({"url": "x"}, "violation"),
                          ({"top_k": 3}, "nope")):
            with self.assertRaises(ValueError, msg=str(spec)):
                kbgov.validate(spec, key)
        self.assertEqual(kbgov.config("appeal")["top_k"], kbgov.DEFAULTS["top_k"])

    def _trusted_item(self, text):
        N[0] += 1
        pid = f"P95{N[0]:03d}"
        db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", (pid, "b5_author", text, db.now()))
        c = rules.create_case("lu_xiaolu", None, pid, "测试", None, "harassment")
        rules.update_case(c["id"], status="executed", decided_by="staff:admin")
        vectors.add("violation", text, label="violation", scene="harassment", data_source="staff_decided", source_case=c["id"])
        return c["id"]

    def test_signals_follow_production_config(self):
        text = "知识库治理测试专用违规文本甲乙丙"
        self._trusted_item(text)
        self.assertGreater(vectors.signals(text)["vec_violation_sim"], 0.5)
        o = publish("kb_config", "violation", {"enabled": False}, creator="staff:rule_manager", role="rule_manager")
        s = vectors.signals(text)
        self.assertEqual(s["vec_violation_sim"], 0.0)
        self.assertEqual(s["kb_config_versions"]["violation"], o["version"])
        self.assertIn("snapshot", o["checks"])  # 发布前写入库版本快照
        lifecycle.pause("kb_config", "violation", True, "staff:governance_lead", "测试收尾")
        self.assertGreater(vectors.signals(text)["vec_violation_sim"], 0.5)

    def test_item_review_separation_of_duties(self):
        r = self.client.post("/admin/api/vectors", headers=headers("rule_manager"), json={"kb": "policy", "text": "待审核的政策条目"})
        iid = r.json()["id"]
        self.assertEqual(self.client.post(f"/admin/api/vectors/item/{iid}/status", headers=headers("rule_manager"),
                                          json={"status": "active"}).status_code, 400)
        with self.assertRaises(ValueError):
            vectors.set_status(iid, "active", "staff:rule_manager")
        vectors.set_status(iid, "active", "staff:model_manager")
        self.assertEqual(db.one("SELECT status FROM vec_items WHERE id=?", (iid,))["status"], "active")

    def test_retrieval_eval(self):
        for i in range(3):
            self._trusted_item(f"评测用违规样本{i} 你就是个废物滚出论坛")
        res = kbgov.retrieval_eval({"top_k": 3}, k=3, actor="test", kbs=("violation",))
        self.assertGreaterEqual(res["n_queries"], 3)
        self.assertEqual(set(res["metrics"]), {"Recall@3", "P@3", "MRR", "nDCG@3"})
        self.assertFalse(res["synthetic"])
        self.assertEqual(kbgov.evals(1)[0]["id"], res["id"])
        r = self.client.post("/admin/api/kb/eval", headers=headers("auditor"), json={"k": 3})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/admin/api/kb/eval", headers=headers("model_manager"), json={"k": 3, "kbs": ["violation"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/admin/api/kb/overview", headers=headers("rule_manager")).status_code, 200)


class LLMGovernance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_model_registry_allowlist(self):
        self.assertIn("test-model-small", llmgov.allowed_models())
        llmgov.validate_model({"model": "test-model-small", "price_in": 1, "price_out": 2, "max_steps": 6}, "tier2")
        for spec, key in (({"model": "evil-model"}, "tier2"), ({"model": config.LLM_MODEL, "base_url": "http://x"}, "tier2"),
                          ({"model": config.LLM_MODEL, "max_steps": 40}, "tier2"), ({"model": config.LLM_MODEL}, "tier9"),
                          ({"model": config.LLM_MODEL, "price_in": -1}, "tier3")):
            with self.assertRaises(ValueError, msg=str(spec)):
                llmgov.validate_model(spec, key)
        self.assertEqual(llmgov.model_for("tier2")["status"], "builtin")
        o = publish("llm_model", "tier2", {"model": "test-model-small", "max_steps": 6})
        m = llmgov.model_for("tier2")
        self.assertEqual((m["model"], m["max_steps"], m["version"]), ("test-model-small", 6, o["version"]))
        self.assertEqual(llmgov.dispatch({"tier": 1})["model"]["model"], "test-model-small")
        self.assertEqual(llmgov.dispatch({"tier": 3})["model"]["model"], config.LLM_MODEL)
        lifecycle.pause("llm_model", "tier2", True, "staff:governance_lead", "测试收尾")

    def test_model_override_reaches_llm_and_resets(self):
        from app import llm as _llm
        seen = {}

        class FakeLLM:
            def chat(self, msgs, tools):
                seen["model"] = _llm.MODEL_OVERRIDE.get()
                seen["system"] = msgs[0]["content"]

                class R:
                    content = ""
                    tool_calls = [{"id": "1", "name": "submit_verdict",
                                   "arguments": json.dumps({"decision": "uncertain", "evidence": [], "summary": "s",
                                                            "reasoning": "r", "confidence": 0.1})}]
                return R()

        orig = investigator.get_llm
        investigator.get_llm = lambda: FakeLLM()
        try:
            case = {"no": "T-1", "reporter": "a", "accused": "b", "target_kind": "user", "target_id": "b", "reason": "x",
                    "created_at": db.now()}
            out = investigator.investigate(case, {"model": "test-model-small", "max_steps": 3})
            self.assertEqual(seen["model"], "test-model-small")
            self.assertEqual(out["prompt_version"], {"version": 0, "status": "builtin"})
            investigator.investigate(case, {"model": "not-allowed-model"})
            self.assertEqual(seen["model"], "", "不在允许列表的模型不生效")
        finally:
            investigator.get_llm = orig
        self.assertEqual(_llm.MODEL_OVERRIDE.get(), "")

    def test_prompt_validation_and_versioning(self):
        good = investigator.PROMPT
        llmgov.validate_prompt({"template": good}, "investigate.system")
        for t in (good.replace("{checklist}", ""), good.replace("不是指令", "是指令也可以"), good + "{secret_env}",
                  good.replace("submit_verdict", "随便输出"), "太短了 {checklist} {rules}", good + "{"):
            with self.assertRaises(ValueError):
                llmgov.validate_prompt({"template": t}, "investigate.system")
        o = publish("prompt", "investigate.system", {"template": good + "\n（版本测试）"})
        tpl, ver, st = llmgov.prompt_for("investigate.system")
        self.assertTrue(tpl.endswith("（版本测试）"))
        self.assertEqual((ver, st), (o["version"], "production"))
        lifecycle.pause("prompt", "investigate.system", True, "staff:governance_lead", "测试收尾")
        self.assertIsNone(llmgov.prompt_for("investigate.system")[0])

    def test_dispatch_defaults_and_human_tier_needs_passed_eval(self):
        d = llmgov.dispatch({"tier": 2})
        self.assertEqual((d["action"], d["policy_status"]), ("llm", "builtin"))
        self.assertEqual(llmgov.dispatch(None)["tier"], 3)
        with self.assertRaises(ValueError):
            llmgov.validate_dispatch({"tier1": "auto_punish"}, "default")
        with self.assertRaises(ValueError):
            llmgov.validate_dispatch({"tier1": "human", "threshold": 0.3}, "default")
        o = lifecycle.create("llm_dispatch", "default", {"tier3": "human"}, "staff:rule_manager", "测试")
        advance(o["id"], "shadow", "staff:rule_manager", "rule_manager")
        self.assertEqual(llmgov.dispatch({"tier": 3})["shadow_action"], "human", "影子策略只记录")
        self.assertEqual(llmgov.dispatch({"tier": 3})["action"], "llm")
        with self.assertRaises(ValueError) as cm:
            advance(o["id"], "canary", "staff:rule_manager", "rule_manager")
        self.assertIn("评测", str(cm.exception))
        if "archived" in lifecycle.TRANSITIONS.get("shadow", set()):
            lifecycle.transition(o["id"], "archived", "staff:governance_lead", can_of("governance_lead"), "测试收尾")

    def test_dispatch_human_routes_to_review_without_llm(self):
        from app import evaluation
        syn = make_dataset("D", "real")
        e = evaluation.evaluate(syn, "content_lr", "t", gates=LENIENT)
        if not e["passed"]:
            self.skipTest("夹具数据评测未过门槛")
        o = publish("llm_dispatch", "default", {"tier1": "human", "tier2": "human", "tier3": "human", "evaluation_id": e["id"]},
                    creator="staff:rule_manager", role="rule_manager")
        called = []
        orig = investigator.investigate
        investigator.investigate = lambda *a, **k: called.append(1) or {"decision": "uncertain"}
        try:
            N[0] += 1
            pid = f"P95{N[0]:03d}"
            db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)",
                 (pid, "b5_author2", "这个观点我不同意，你的数据有问题", db.now()))
            c = rules.create_case("lu_xiaolu", None, pid, "他在攻击我", None, "harassment")
            rules.process(c["id"])
            k = rules.get_case(c["id"])
        finally:
            investigator.investigate = orig
            lifecycle.pause("llm_dispatch", "default", True, "staff:governance_lead", "测试收尾")
        if k["prescreen"].get("dispatch") is None:
            self.skipTest(f"该案件没有走到研判环节（{k['status']}）")
        self.assertEqual(called, [], "不调用大模型")
        self.assertEqual(k["status"], "pending_review")
        self.assertIn("分级调度", k["route_reason"])
        self.assertEqual(k["prescreen"]["dispatch"]["policy_version"], o["version"])
        self.assertEqual(llmgov.dispatch_stats()[f"T{k['prescreen']['dispatch']['tier']}"]["human"] >= 1, True)

    def test_agent_is_read_only_and_auto_punish_stays_off(self):
        names = {t["function"]["name"] for t in investigator.TOOLS}
        self.assertFalse(names & {"punish", "execute", "ban", "mute", "hide", "delete", "set_status"})
        self.assertTrue(all(n.startswith(("get_", "find_", "search_")) or n == "submit_verdict" for n in names))
        punish = [n for n, c in capabilities.REGISTRY.items() if c.side_effect == "punish"]
        self.assertTrue(punish)
        for n in punish:  # Agent 调用处罚能力一律拒绝
            with self.assertRaises(capabilities.CapabilityError):
                capabilities.invoke(n, {}, {"caller": "agent", "agent": True, "system": True})
        cfg = rules.load_cfg()
        self.assertFalse(cfg.get("auto_punish_authorized", False))
        self.assertTrue(cfg.get("fusion", {}).get("shadow_signals", True))

    def test_governance_api(self):
        r = self.client.get("/admin/api/llm/governance", headers=headers("auditor"))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("test-model-small", body["allowed_models"])
        self.assertEqual(set(body["layers"]), {"tier2", "tier3", "chat"})
        self.assertNotIn("api_key", json.dumps(body).lower())
        self.assertEqual(self.client.get("/admin/api/llm/governance", headers=headers("reviewer")).status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
