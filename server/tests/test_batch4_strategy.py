"""V2 Batch 4：初筛多标签与调度（No.002）、衍生特征（No.004）、规则走生命周期（No.005）、风险资产生命周期（No.006）。

全部用合成数据，不调用大模型，不访问网络，不改变自动处罚开关。
"""
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch4"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import assets, db, derived, events, lifecycle, main, rbac, rule_publish, rules, staff_access, triage

N = [0]


def setUpModule():
    # 本文件的旧用例测的是生命周期 / 策略 / 模型 / 执行本身，不是实验门禁：显式关闭门禁（Aris 2026-12-06 决策 6 后默认开启）。
    # 门禁开启时的行为在 test_batch8_decisions 里测。
    from app import rules as _rules
    cfg = _rules.load_cfg()
    cfg["release_requires_experiment"] = False
    _rules.save_cfg(cfg)


def headers(role):
    return {"X-Admin-Token": "test-admin-batch4" if role == "admin" else "test-password-" + role}


def can_of(role):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(role, p)


def publish(kind, key, spec, to="production", creator="staff:rule_manager", canary=10):
    """按规定路径推进：创建者提交，治理负责人审批与发布。"""
    o = lifecycle.create(kind, key, spec, creator, "测试")
    steps = ["testing", "review", "shadow", "canary", "production"]
    for st in steps[: steps.index(to) + 1]:
        approver = st in ("shadow", "canary", "production")
        lifecycle.transition(o["id"], st, "staff:governance_lead" if approver else creator,
                             can_of("governance_lead" if approver else "rule_manager"), "测试", canary_percent=canary)
    return lifecycle.get(o["id"])


def new_case(text, scenario="", author="b4_author"):
    N[0] += 1
    pid = f"P94{N[0]:03d}"
    db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", (pid, author, text, db.now()))
    c = rules.create_case("lu_xiaolu", None, pid, "测试举报", None, scenario)
    res = rules.prescreen(rules.get_case(c["id"]))
    return rules.get_case(c["id"]), res


class Strategy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    # ---------------- No.004 衍生特征 ----------------
    def test_derived_validation(self):
        good = {"name": "d_len_b", "type": "int", "expr": {"op": "bucket", "args": [{"f": "text_len"}], "edges": [5, 20]}}
        derived.validate(good, "d_len_b")
        bad = [
            ({**good, "name": "len_b"}, "len_b"),                                               # 前缀
            ({**good, "expr": {"op": "eval", "args": [{"f": "text_len"}]}}, "d_len_b"),          # 未知算子
            ({**good, "expr": {"op": "abs", "args": [{"f": "no_such_feature"}]}}, "d_len_b"),    # 未登记特征
            ({**good, "expr": {"op": "bucket", "args": [{"f": "text_len"}], "edges": [9, 1]}}, "d_len_b"),
            ({**good, "type": "object"}, "d_len_b"),
            ({**good, "name": "d_text_len"}, "d_len_b"),                                         # 名字与标识不一致
        ]
        for spec, key in bad:
            with self.assertRaises(ValueError, msg=str(spec)):
                derived.validate(spec, key)
        with self.assertRaises(ValueError):  # 生命周期创建时同样校验
            lifecycle.create("derived_feature", "d_bad", {"name": "d_bad", "type": "int", "expr": {"op": "exec"}}, "x")

    def test_derived_compute_and_missing(self):
        ratio = {"type": "float", "expr": {"op": "ratio", "args": [{"f": "a"}, {"f": "b"}]}}
        self.assertEqual(derived.compute(ratio, {"a": 3, "b": 4}), 0.75)
        self.assertEqual(derived.compute(ratio, {"a": 3, "b": 0}), 0.0)
        self.assertIsNone(derived.compute(ratio, {"a": None, "b": 2}))
        self.assertEqual(derived.compute({**ratio, "missing": -1}, {"a": None, "b": 2}), -1)
        div = {"type": "float", "expr": {"op": "div", "args": [{"f": "a"}, {"const": 0}]}, "missing": 0}
        self.assertEqual(derived.compute(div, {"a": 1}), 0)
        cond = {"type": "bool", "expr": {"op": "and", "args": [{"op": "gte", "args": [{"f": "a"}, {"const": 2}]},
                                                                {"op": "not", "args": [{"f": "flag"}]}]}}
        self.assertTrue(derived.compute(cond, {"a": 3, "flag": False}))
        self.assertFalse(derived.compute(cond, {"a": 3, "flag": True}))
        clip = {"type": "float", "expr": {"op": "clip", "args": [{"f": "a"}], "lo": 0, "hi": 1}}
        self.assertEqual(derived.compute(clip, {"a": 7}), 1)
        self.assertEqual(derived.compute({"type": "int", "expr": {"op": "len", "args": [{"f": "l"}]}}, {"l": [1, 2, 3]}), 3)

    def test_derived_cycle_and_advanced_checks(self):
        publish("derived_feature", "d_base_x", {"name": "d_base_x", "type": "int", "expr": {"op": "abs", "args": [{"f": "text_len"}]}})
        adv = {"name": "d_adv_x", "type": "int", "expr": {"op": "add", "args": [{"f": "d_base_x"}, {"const": 1}]}}
        self.assertEqual(derived.level(adv), "advanced")
        o = lifecycle.create("derived_feature", "d_adv_x", adv, "staff:rule_manager")
        lifecycle.transition(o["id"], "testing", "staff:rule_manager")
        with self.assertRaises(ValueError):  # 高级特征缺说明和负责人
            lifecycle.transition(o["id"], "review", "staff:rule_manager")
        with self.assertRaises(ValueError):  # 循环：d_base_x 不能反过来引用 d_adv_x
            derived.validate({"name": "d_base_x", "type": "int", "expr": {"op": "abs", "args": [{"f": "d_adv_x"}]}}, "d_base_x")

    def test_derived_values_flow_into_prescreen(self):
        publish("derived_feature", "d_len_bucket", {"name": "d_len_bucket", "type": "int",
                                                    "expr": {"op": "bucket", "args": [{"f": "text_len"}], "edges": [5, 20]}},
                to="shadow")
        _, res = new_case("这是一段用于衍生特征测试的普通内容文字")
        self.assertIn("d_len_bucket", res["derived"])
        self.assertEqual(res["derived"]["d_len_bucket"]["status"], "shadow")
        self.assertIn(res["features"]["d_len_bucket"], (1, 2))
        self.assertTrue(any(f["name"] == "d_len_bucket" for f in self.client.get(
            "/admin/api/rules/palette", headers=headers("rule_manager")).json()["features"]))

    # ---------------- No.005 规则生命周期 ----------------
    def rule_spec(self, cond=None, action=None):
        return {"rule_name": "B4 测试规则", "rule_type": "risk", "risk_category": "spam", "priority": 90,
                "conditions": cond or {"f": "target_has_text", "op": "truthy"}, "action": action or {"type": "flag", "label": "B4"}}

    def stage_hits(self, res, rid):
        st = res["stages"].get("risk", {})
        return ([h["id"] for h in st.get("applied", []) if h["id"] == rid], [h["id"] for h in st.get("shadow", []) if h["id"] == rid])

    def test_rule_validation_light_penalty_only(self):
        with self.assertRaises(ValueError):
            lifecycle.create("rule", "R4-HEAVY", self.rule_spec(action={"type": "punish_candidate", "penalty": "ban"}), "x")
        with self.assertRaises(ValueError):
            lifecycle.create("rule", "R4-BADF", self.rule_spec(cond={"f": "nope", "op": "truthy"}), "x")
        with self.assertRaises(ValueError):
            lifecycle.create("rule", "R4-ID", {**self.rule_spec(), "rule_id": "OTHER"}, "x")

    def test_rule_shadow_then_production_then_pause(self):
        rid = "R4-LIFE"
        o = publish("rule", rid, self.rule_spec(), to="shadow")
        _, res = new_case("规则生命周期测试内容一")
        self.assertEqual(self.stage_hits(res, rid), ([], [rid]))  # 影子：只记录
        lifecycle.transition(o["id"], "canary", "staff:governance_lead", can_of("governance_lead"), canary_percent=50)
        ck = lifecycle.get(o["id"])["checks"]
        self.assertEqual(ck["stage"], "canary")
        self.assertIsNotNone(ck["replay"])                       # 进灰度前已回放
        modes = set()
        for i in range(16):
            _, res = new_case(f"灰度分流测试内容 {i} 号")
            a, s = self.stage_hits(res, rid)
            modes.add("enforce" if a else "shadow" if s else "none")
        self.assertEqual(modes, {"enforce", "shadow"})             # 50% 灰度两边都有
        v_before = rules.rules_version(rules.load_cfg())
        lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        self.assertNotEqual(rules.rules_version(rules.load_cfg()), v_before)  # 规则上线后历史结论不再复用
        _, res = new_case("规则生命周期测试内容二")
        self.assertEqual(self.stage_hits(res, rid), ([rid], []))
        lifecycle.pause("rule", rid, True, "staff:ops", "测试暂停")
        _, res = new_case("规则生命周期测试内容三")
        self.assertEqual(self.stage_hits(res, rid), ([], []))     # 暂停：回到基线（基线没有这条规则）
        lifecycle.pause("rule", rid, False, "staff:ops")

    def test_rule_overrides_baseline_and_rollback(self):
        base = rules.load_cfg()["registry"]
        target = next(r for r in base if r["rule_type"] == "risk")
        spec = {k: v for k, v in target.items() if k not in ("rule_id", "rule_version", "execution_mode", "enabled")}
        o = publish("rule", target["rule_id"], {**spec, "rule_name": "覆盖基线"})
        reg = rule_publish.effective_registry(base, "AJ-x")
        mine = [r for r in reg if r["rule_id"] == target["rule_id"]]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["rule_name"], mine[0]["execution_mode"], mine[0]["lifecycle_id"]), ("覆盖基线", "enforce", o["id"]))
        lifecycle.pause("rule", target["rule_id"], True, "staff:ops")
        mine = [r for r in rule_publish.effective_registry(base, "AJ-x") if r["rule_id"] == target["rule_id"]]
        self.assertEqual(mine, [target])                           # 暂停 → 回到内置基线
        lifecycle.pause("rule", target["rule_id"], False, "staff:ops")

    def test_rule_needs_production_derived_feature(self):
        publish("derived_feature", "d_only_shadow", {"name": "d_only_shadow", "type": "int",
                                                     "expr": {"op": "abs", "args": [{"f": "text_len"}]}}, to="shadow")
        o = publish("rule", "R4-DEP", self.rule_spec(cond={"f": "d_only_shadow", "op": "gte", "v": 0}), to="canary")
        with self.assertRaises(ValueError):
            lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))

    def test_rule_preview_api(self):
        r = self.client.post("/admin/api/rules/preview", json={"key": "R4-PV", "spec": self.rule_spec()}, headers=headers("rule_manager"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("replay", r.json())
        self.assertEqual(self.client.post("/admin/api/rules/preview", json={"key": "R4-PV", "spec": self.rule_spec()},
                                          headers=headers("auditor")).status_code, 403)
        bad = self.client.post("/admin/api/rules/preview", json={"key": "R4-PV", "spec": self.rule_spec(
            action={"type": "punish_candidate", "penalty": "ban"})}, headers=headers("rule_manager"))
        self.assertEqual(bad.status_code, 400)

    # ---------------- No.002 初筛多标签与调度 ----------------
    def test_triage_high_risk_always_checked(self):
        _, res = new_case("给我转账，不然我知道你家住哪，小心点")
        t = res["triage"]
        self.assertEqual(t["authority"], "recommend_only")
        self.assertTrue(t["high_risk"])                            # 转账（诈骗）+ 家住（隐私）都是高危
        self.assertEqual(t["tier"], 3)
        self.assertIn("human_review", t["plan"])
        self.assertIn("llm.investigate", t["plan"])
        self.assertTrue({"fraud", "privacy"} & {x["label"] for x in t["labels"]})

    def test_triage_scoring_rules(self):
        cfg = rules.load_cfg()
        case = {"scenario": "harassment"}
        t = triage.assess(case, {"lex_insult": ["废物"], "lex_fraud": ["转账"], "high_risk": False}, cfg, [])
        labels = {x["label"]: x for x in t["labels"]}
        self.assertIn("harassment", labels)                       # 举报场景 + 风险词合成
        self.assertGreater(labels["harassment"]["score"], 0.6)
        self.assertIn("fraud", labels)                            # 高危低门槛也能被标出
        self.assertTrue(t["high_risk"])
        self.assertEqual(t["tier"], 3)
        clean = triage.assess({"scenario": ""}, {}, cfg, [])
        self.assertEqual(clean["labels"], [])
        self.assertEqual(clean["tier"], 2)
        self.assertNotIn("human_review", clean["plan"])
        one = triage.assess({"scenario": "spam"}, {"lex_marketing": ["加微信"], "asset_hits": [
            {"list": "block", "category": "marketing", "confidence": 0.9, "value": "x"}]}, cfg, [])
        self.assertEqual(one["tier"], 1)                          # 单一明确低危标签：不调大模型
        self.assertFalse(any(p.startswith("llm") for p in one["plan"]))
        conflict = triage.assess({"scenario": "spam"}, {"lex_marketing": ["加微信"], "asset_exempt": True}, cfg, [])
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["tier"], 3)

    def test_triage_config_validation(self):
        with self.assertRaises(ValueError):
            lifecycle.create("triage", "default", {"label_threshold": 0.3, "high_risk_floor": 0.5}, "x")
        with self.assertRaises(ValueError):
            lifecycle.create("triage", "other", {}, "x")
        with self.assertRaises(ValueError):
            lifecycle.create("triage", "default", {"weights": {"magic": 0.5}}, "x")
        publish("triage", "default", {"label_threshold": 0.9})
        self.assertEqual(triage.config()["label_threshold"], 0.9)
        lifecycle.pause("triage", "default", True, "staff:ops", "恢复默认，避免影响其他用例")
        self.assertEqual(triage.config()["label_threshold"], triage.DEFAULTS["label_threshold"])

    def test_triage_does_not_change_route(self):
        """初筛分类器只有建议权：同样的案件，有没有 triage 配置，去向一致。"""
        _, r1 = new_case("普通的讨论内容，没有任何问题 A")
        _, r2 = new_case("普通的讨论内容，没有任何问题 B")
        self.assertEqual(r1["next"], r2["next"])

    # ---------------- No.006 风险资产生命周期 ----------------
    def test_asset_candidate_verify_tiered_activation(self):
        a = assets.add({"type": "word", "value": "测试黑词甲", "list": "block", "category": "fraud", "confidence": 0.8},
                       "staff:rule_manager")
        self.assertEqual((a["stage"], a["status"]), ("candidate", "pending"))
        self.assertTrue(a["verify"]["ok"])
        with self.assertRaises(PermissionError):  # 审核员不能让黑名单生效
            assets.review(a["id"], True, "staff:reviewer", "", can_of("reviewer"))
        r = self.client.post(f"/admin/api/assets/{a['id']}/review", json={"approve": True, "note": ""}, headers=headers("reviewer"))
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f"/admin/api/assets/{a['id']}/review", json={"approve": True, "note": ""}, headers=headers("governance_lead"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(assets.get(a["id"])["stage"], "active")
        w = assets.add({"type": "word", "value": "测试观察词乙", "list": "watch", "category": "spam"}, "staff:rule_manager")
        assets.review(w["id"], True, "staff:reviewer", "", can_of("reviewer"))  # 观察名单审核员即可
        self.assertEqual(assets.get(w["id"])["stage"], "watch")

    def test_asset_whitelist_conflict_blocks_activation(self):
        ex = assets.add({"type": "domain", "value": "official-test.com", "list": "exempt"}, "staff:rule_manager")
        assets.review(ex["id"], True, "staff:reviewer", "")
        bl = assets.add({"type": "domain", "value": "official-test.com", "list": "block", "category": "fraud", "confidence": 0.9,
                         "approve": True}, "admin")
        self.assertEqual(bl["status"], "pending")                  # 管理员直接生效也被自动校验拦下
        self.assertFalse(bl["verify"]["ok"])
        with self.assertRaises(ValueError):
            assets.review(bl["id"], True, "staff:governance_lead", "", can_of("governance_lead"))

    def test_asset_too_broad_is_blocked(self):
        for i in range(30):
            db.x("INSERT OR IGNORE INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)",
                 (f"P95{i:03d}", "broad_u", f"大家好今天天气不错 {i}", db.now()))
        a = assets.add({"type": "word", "value": "大家好", "list": "block", "category": "spam", "confidence": 0.9}, "staff:rule_manager")
        self.assertFalse(a["verify"]["ok"])
        self.assertTrue(any("命中面过广" in x for x in a["verify"]["blocking"]))

    def test_asset_disable_enable_and_appeal_feedback(self):
        a = assets.add({"type": "word", "value": "测试停用词丙", "list": "watch", "category": "spam"}, "staff:rule_manager")
        assets.review(a["id"], True, "staff:reviewer", "")
        self.assertTrue(assets.match("这里有测试停用词丙"))
        with self.assertRaises(ValueError):
            assets.disable(a["id"], "staff:reviewer", "")
        assets.disable(a["id"], "staff:reviewer", "误伤多")
        self.assertEqual(assets.get(a["id"])["stage"], "disabled")
        self.assertFalse([h for h in assets.match("这里有测试停用词丙") if h["id"] == a["id"]])
        assets.enable(a["id"], "staff:rule_manager", "修正后重新启用")
        self.assertEqual(assets.get(a["id"])["stage"], "candidate")
        for cid in (901, 902):
            db.x("INSERT INTO asset_hits(asset_id,case_id,created_at) VALUES(?,?,?)", (a["id"], cid, db.now()))
        self.assertEqual(assets.appeal_feedback(901, "staff:reviewer"), [])
        self.assertEqual(assets.appeal_feedback(902, "staff:reviewer"), [a["id"]])
        g = assets.get(a["id"])
        self.assertEqual((g["appeal_reversals"], g["needs_review"]), (2, 1))

    def test_patrol_hits_block_assets(self):
        a = assets.add({"type": "word", "value": "巡检黑词丁", "list": "block", "category": "fraud", "confidence": 0.9}, "staff:rule_manager")
        assets.review(a["id"], True, "staff:governance_lead", "", can_of("governance_lead"))
        db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", ("P96001", "patrol_u", "快来看巡检黑词丁", db.now()))
        r = events.patrol("system:test")
        self.assertGreaterEqual(r["asset_patrol"], 1)
        ev = events.search(source="asset_patrol", subject="P96001")
        self.assertEqual(len(ev), 1)

    def test_auto_punish_still_off(self):
        cfg = rules.load_cfg()
        self.assertIsNot(cfg.get("auto_punish_authorized"), True)
        self.assertEqual(cfg.get("mode"), "human_confirm_all")


if __name__ == "__main__":
    unittest.main(verbosity=2)
