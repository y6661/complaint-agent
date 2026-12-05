"""V2 Batch 3：统一版本生命周期、职责分离、灰度/回滚/暂停、变更审计、临时授权与二次验证、
接口注册中心（No.003）、风险事件中心（No.001）、八类角色。

全部用合成数据，不调用大模型，不访问网络，不改变自动处罚开关。
"""
import os
import tempfile
import time
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch3"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa")
) + ",rule_manager2:rule_manager:test-password-rm2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import capabilities, config, db, events, lifecycle, main, rbac, rules, staff_access

PW = {"admin": "test-admin-batch3", "rule_manager2": "test-password-rm2"}


def setUpModule():
    # 本文件的旧用例测的是生命周期 / 策略 / 模型 / 执行本身，不是实验门禁：显式关闭门禁（Aris 2026-12-06 决策 6 后默认开启）。
    # 门禁开启时的行为在 test_batch8_decisions 里测。
    from app import rules as _rules
    cfg = _rules.load_cfg()
    cfg["release_requires_experiment"] = False
    _rules.save_cfg(cfg)


def headers(role):
    return {"X-Admin-Token": PW.get(role) or "test-password-" + role}


def can_of(role, name=None):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(name or role, p)


class Governance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    # ---------------- 生命周期 ----------------
    def walk_to_production(self, kind, key, spec, creator="staff:rule_manager", approver="staff:governance_lead"):
        o = lifecycle.create(kind, key, spec, creator, "测试")
        lifecycle.transition(o["id"], "testing", creator, can_of("rule_manager"))
        lifecycle.transition(o["id"], "review", creator, can_of("rule_manager"))
        lifecycle.transition(o["id"], "shadow", approver, can_of("governance_lead"), "审批通过")
        with self.assertRaises(PermissionError):  # No.005：影子转灰度需要审批，且不能是创建者
            lifecycle.transition(o["id"], "canary", creator, can_of("rule_manager"), canary_percent=10)
        lifecycle.transition(o["id"], "canary", approver, can_of("governance_lead"), "影子结果可接受", canary_percent=10)
        return lifecycle.transition(o["id"], "production", approver, can_of("governance_lead"), "发布", "T-1")

    def test_lifecycle_path_and_illegal_jumps(self):
        o = lifecycle.create("experiment", "lc-path", {"a": 1}, "staff:model_manager")
        self.assertEqual(o["status"], "draft")
        self.assertEqual(o["version"], 1)
        for bad in ("production", "shadow", "canary", "review"):
            with self.assertRaises(ValueError):
                lifecycle.transition(o["id"], bad, "staff:model_manager", lambda p: True)
        v2 = lifecycle.create("experiment", "lc-path", {"a": 2}, "staff:model_manager")
        self.assertEqual(v2["version"], 2)
        lifecycle.update_draft(o["id"], {"a": 3}, "staff:model_manager")
        self.assertEqual(lifecycle.get(o["id"])["spec"], {"a": 3})
        lifecycle.transition(o["id"], "testing", "staff:model_manager")
        with self.assertRaises(ValueError):  # 非草稿不能改
            lifecycle.update_draft(o["id"], {"a": 4}, "staff:model_manager")

    def test_separation_of_duties_and_permissions(self):
        o = lifecycle.create("experiment", "lc-sod", {}, "staff:governance_lead")
        lifecycle.transition(o["id"], "testing", "staff:governance_lead")
        lifecycle.transition(o["id"], "review", "staff:governance_lead")
        with self.assertRaises(PermissionError):  # 创建者自己审批
            lifecycle.transition(o["id"], "shadow", "staff:governance_lead", can_of("governance_lead"))
        with self.assertRaises(PermissionError):  # 没有审批权限
            lifecycle.transition(o["id"], "shadow", "staff:reviewer", can_of("reviewer"))
        lifecycle.transition(o["id"], "shadow", "admin", can_of("admin"))
        self.assertEqual(lifecycle.approvals(o["id"])[0]["approver"], "admin")

    def test_canary_production_rollback_pause_and_change_log(self):
        v1 = self.walk_to_production("experiment", "lc-roll", {"v": 1})
        self.assertEqual(v1["status"], "production")
        self.assertEqual(lifecycle.active("experiment", "lc-roll")["version"], 1)
        with self.assertRaises(ValueError):  # 灰度比例越界
            o = lifecycle.create("experiment", "lc-roll", {"v": 9}, "staff:rule_manager")
            for to in ("testing", "review"):
                lifecycle.transition(o["id"], to, "staff:rule_manager")
            lifecycle.transition(o["id"], "shadow", "admin", can_of("admin"))
            lifecycle.transition(o["id"], "canary", "admin", can_of("admin"), canary_percent=80)
        lifecycle.transition(o["id"], "archived", "staff:rule_manager")
        v2 = self.walk_to_production("experiment", "lc-roll", {"v": 2})
        self.assertEqual(lifecycle.active("experiment", "lc-roll")["id"], v2["id"])
        self.assertEqual(lifecycle.get(v1["id"])["status"], "deprecated")
        with self.assertRaises(PermissionError):
            lifecycle.rollback("experiment", "lc-roll", "staff:rule_manager", can_of("rule_manager"))
        back = lifecycle.rollback("experiment", "lc-roll", "admin", can_of("admin"), "v2 误判多")
        self.assertEqual(back["id"], v1["id"])
        self.assertEqual(lifecycle.get(v2["id"])["status"], "deprecated")
        lifecycle.pause("experiment", "lc-roll", True, "staff:ops", "紧急")
        self.assertIsNone(lifecycle.active("experiment", "lc-roll"))
        self.assertIsNone(lifecycle.resolve("experiment", "lc-roll", "case-1"))
        lifecycle.pause("experiment", "lc-roll", False, "staff:ops")
        self.assertEqual(lifecycle.resolve("experiment", "lc-roll")["id"], v1["id"])
        actions = [c["action"] for c in lifecycle.changes("experiment", "lc-roll")]
        for a in ("create", "canary->production", "production->deprecated", "rollback", "pause", "resume"):
            self.assertTrue(any(a in x for x in actions), a)
        prod = next(c for c in lifecycle.changes("experiment", "lc-roll") if c["action"] == "canary->production")
        self.assertEqual(prod["ticket"], "T-1")
        self.assertTrue(prod["approval_id"])

    def test_canary_split_is_stable_and_bounded(self):
        units = [f"case-{i}" for i in range(2000)]
        hit = sum(lifecycle.in_canary(u, 10, "s") for u in units)
        self.assertTrue(120 < hit < 280, hit)
        self.assertEqual([lifecycle.in_canary(u, 10, "s") for u in units[:50]],
                         [lifecycle.in_canary(u, 10, "s") for u in units[:50]])

    def test_checks_block_review_and_dependency_snapshot(self):
        lifecycle.register_check("experiment", lambda o: ["缺少评测报告"] if o["spec"].get("need_report") else [])
        o = lifecycle.create("experiment", "lc-check", {"need_report": True}, "staff:model_manager")
        lifecycle.transition(o["id"], "testing", "staff:model_manager")
        with self.assertRaises(ValueError):
            lifecycle.transition(o["id"], "review", "staff:model_manager")
        self.assertEqual(lifecycle.changes("experiment", "lc-check")[0]["result"], "rejected")
        self.walk_to_production("experiment", "lc-dep", {})
        d = lifecycle.create("experiment", "lc-depender", {}, "staff:model_manager", depends_on=[("experiment", "lc-dep")])
        self.assertEqual(d["deps"], {"experiment:lc-dep": 1})

    # ---------------- 临时授权与二次验证 ----------------
    def test_grants_and_step_up(self):
        admin = {"name": "admin", "role": "admin"}
        with self.assertRaises(ValueError):
            staff_access.grant("admin", "rules.edit", admin, 8, "x")
        with self.assertRaises(ValueError):
            staff_access.grant("ops", "release.production", admin, 8, "x")
        with self.assertRaises(ValueError):
            staff_access.grant("ops", "rules.edit", admin, 8, " ")
        self.assertFalse(rbac.can("ops", "rules.edit"))
        g = staff_access.grant("ops", "rules.edit", admin, 999, "值班修规则")
        self.assertTrue(staff_access.has_grant("ops", "rules.edit"))
        self.assertLessEqual(g["expires_at"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 73 * 3600)))
        r = self.client.get("/admin/api/me", headers=headers("ops")).json()
        self.assertIn("rules.edit", r.get("perms", []))
        staff_access.revoke_grant(g["id"])
        self.assertFalse(staff_access.has_grant("ops", "rules.edit"))
        # 接口：授权需要本人口令二次验证
        body = {"name": "ops", "perm": "rules.edit", "hours": 1, "reason": "测试"}
        self.assertEqual(self.client.post("/admin/api/grants", json=body, headers=headers("admin")).status_code, 403)
        body["password"] = "test-password-ops"  # 别人的口令也不行
        self.assertEqual(self.client.post("/admin/api/grants", json=body, headers=headers("admin")).status_code, 403)
        body["password"] = PW["admin"]
        self.assertEqual(self.client.post("/admin/api/grants", json=body, headers=headers("admin")).status_code, 200)
        self.assertEqual(self.client.post("/admin/api/grants", json=body, headers=headers("governance_lead")).status_code, 403)

    def test_governance_api_end_to_end(self):
        c = self.client
        spec = {"kind": "experiment", "key": "api-obj", "spec": {"x": 1}, "reason": "接口测试"}
        self.assertEqual(c.post("/admin/api/governance/objects", json=spec, headers=headers("reviewer")).status_code, 403)
        self.assertEqual(c.post("/admin/api/governance/objects", json={**spec, "kind": "penalty_matrix"},
                                headers=headers("rule_manager")).status_code, 403)
        rule = {"rule_name": "接口测试规则", "rule_type": "risk", "risk_category": "spam", "priority": 50,
                "conditions": {"f": "marketing", "op": "truthy"}, "action": {"type": "flag", "label": "接口测试"}}
        o = c.post("/admin/api/governance/objects", json={**spec, "kind": "rule", "spec": rule}, headers=headers("rule_manager")).json()
        oid = o["id"]
        tr = lambda role, to, **kw: c.post(f"/admin/api/governance/objects/{oid}/transition", json={"to": to, **kw},
                                           headers=headers(role))
        self.assertEqual(tr("auditor", "testing").status_code, 403)
        self.assertEqual(tr("rule_manager", "testing").status_code, 200)
        self.assertEqual(tr("rule_manager", "review").status_code, 200)
        self.assertEqual(tr("rule_manager", "shadow").status_code, 403)       # 无审批权 + 创建者
        self.assertEqual(tr("governance_lead", "shadow").status_code, 200)
        self.assertEqual(tr("rule_manager2", "canary", canary_percent=5).status_code, 403)  # 无审批权
        self.assertEqual(tr("governance_lead", "canary", canary_percent=5).status_code, 200)
        self.assertEqual(tr("governance_lead", "production").status_code, 403)  # 缺二次验证
        self.assertEqual(tr("governance_lead", "production", password="test-password-governance_lead").status_code, 200)
        self.assertEqual(c.get(f"/admin/api/governance/objects/{oid}", headers=headers("auditor")).json()["status"], "production")
        self.assertEqual(c.get("/admin/api/governance/changes", headers=headers("rule_manager")).status_code, 403)
        self.assertTrue(c.get("/admin/api/governance/changes?key=api-obj", headers=headers("auditor")).json()["changes"])
        self.assertEqual(c.post("/admin/api/governance/pause", json={"kind": "rule", "key": "api-obj"},
                                headers=headers("ops")).status_code, 200)
        self.assertEqual(c.post("/admin/api/governance/rollback", json={"kind": "rule", "key": "api-obj"},
                                headers=headers("ops")).status_code, 403)

    # ---------------- 接口注册中心 ----------------
    def test_capability_registry_is_complete_and_standard(self):
        caps = {c["name"]: c for c in capabilities.listing()}
        for n in ("content.get", "message.get", "user.profile", "user.violations", "report.history", "assets.match",
                  "features.case", "ml.infer", "kb.search", "llm.investigate", "review.enqueue", "penalty.execute"):
            self.assertIn(n, caps)
            for f in ("title", "description", "inputs", "outputs", "perm", "side_effect", "timeout_s", "version", "errors"):
                self.assertIn(f, caps[n], (n, f))
        self.assertEqual(caps["penalty.execute"]["side_effect"], "punish")
        self.assertEqual(caps["llm.investigate"]["side_effect"], "llm")

    def test_capability_invoke_boundaries(self):
        db.x("INSERT OR IGNORE INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", ("P3CAP", "cap_user", "测试内容", db.now()))
        r = capabilities.invoke("content.get", {"content_id": "P3CAP"}, {"caller": "t", "can": can_of("reviewer")})
        self.assertTrue(r["ok"])
        with self.assertRaises(capabilities.CapabilityError) as e:
            capabilities.invoke("content.get", {}, {"caller": "t", "system": True})
        self.assertEqual(e.exception.code, "invalid_input")
        with self.assertRaises(capabilities.CapabilityError):
            capabilities.invoke("content.get", {"content_id": 5}, {"caller": "t", "system": True})
        with self.assertRaises(capabilities.CapabilityError) as e:
            capabilities.invoke("content.get", {"content_id": "P3CAP"}, {"caller": "t", "can": can_of("labeler")})
        self.assertEqual(e.exception.code, "forbidden")
        for ctx in ({"caller": "agent", "agent": True, "system": True}, {"caller": "staff:admin", "can": lambda p: True}):
            with self.assertRaises(capabilities.CapabilityError) as e:
                capabilities.invoke("penalty.execute", {"case_id": 1, "rule_id": "R1", "penalty": "warn"}, ctx)
            self.assertEqual(e.exception.code, "forbidden")
        with self.assertRaises(capabilities.CapabilityError):
            capabilities.invoke("llm.investigate", {"case_id": 1}, {"caller": "t", "system": True})
        self.assertTrue(db.one("SELECT COUNT(*) n FROM capability_calls WHERE name='content.get'")["n"] >= 1)

    def test_capability_timeout_fallback_and_disable(self):
        capabilities.register(capabilities.Capability(
            name="test.slow", title="慢接口", description="测试", inputs={}, outputs={}, perm="view", side_effect="read",
            fn=lambda: time.sleep(1.0), timeout_s=0.2))
        r = capabilities.invoke("test.slow", {}, {"caller": "t", "system": True})
        self.assertEqual((r["ok"], r["code"]), (False, "timeout"))
        with self.assertRaises(ValueError):
            lifecycle.create("capability_config", "test.slow", {"timeout_s": 999}, "staff:model_manager")
        o = lifecycle.create("capability_config", "test.slow", {"on_error": "fallback", "fallback_value": [], "timeout_s": 0.2},
                             "staff:model_manager")
        for to in ("testing", "review"):
            lifecycle.transition(o["id"], to, "staff:model_manager")
        lifecycle.transition(o["id"], "shadow", "admin", can_of("admin"))
        lifecycle.transition(o["id"], "canary", "admin", can_of("admin"), canary_percent=1)
        lifecycle.transition(o["id"], "production", "admin", can_of("admin"))
        r = capabilities.invoke("test.slow", {}, {"caller": "t", "system": True})
        self.assertTrue(r["fallback"])
        self.assertEqual(r["result"], [])
        d = lifecycle.create("capability_config", "test.slow", {"enabled": False}, "staff:model_manager")
        for to in ("testing", "review"):
            lifecycle.transition(d["id"], to, "staff:model_manager")
        lifecycle.transition(d["id"], "shadow", "admin", can_of("admin"))
        lifecycle.transition(d["id"], "canary", "admin", can_of("admin"), canary_percent=1)
        lifecycle.transition(d["id"], "production", "admin", can_of("admin"))
        with self.assertRaises(capabilities.CapabilityError) as e:
            capabilities.invoke("test.slow", {}, {"caller": "t", "system": True})
        self.assertEqual(e.exception.code, "disabled")

    def test_capability_api_only_allows_read(self):
        c = self.client
        self.assertEqual(c.post("/admin/api/capabilities/penalty.execute/invoke", json={"args": {}},
                                headers=headers("admin")).status_code, 403)
        self.assertEqual(c.post("/admin/api/capabilities/llm.investigate/invoke", json={"args": {"case_id": 1}},
                                headers=headers("admin")).status_code, 403)
        self.assertEqual(c.post("/admin/api/capabilities/review.enqueue/invoke", json={"args": {}},
                                headers=headers("admin")).status_code, 403)
        r = c.post("/admin/api/capabilities/kb.search/invoke", json={"args": {"query": "辱骂"}}, headers=headers("rule_manager"))
        self.assertEqual(r.status_code, 200)

    # ---------------- 风险事件中心 ----------------
    def test_events_sync_link_merge_close(self):
        db.x("INSERT OR IGNORE INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", ("P93001", "ev_user", "骂人内容", db.now()))
        case = rules.create_case("lu_xiaolu", None, "P93001", "事件测试", None, "harassment")
        n1 = events.sync_cases()
        self.assertGreaterEqual(n1, 1)
        self.assertEqual(events.sync_cases(), 0)  # 幂等
        ev = events.search(source="report", subject="P93001")[0]
        self.assertEqual((ev["mode"], ev["status"], ev["case_id"]), ("passive", "linked", case["id"]))
        m1 = events.add("passive", "manual", "user", "u-1", {"description": "a"}, "staff:reviewer")
        self.assertIsNone(events.add("passive", "manual", "user", "u-1", {"description": "a"}, "staff:reviewer"))
        m2 = events.add("passive", "manual", "user", "u-1", {"description": "b"}, "staff:reviewer")
        events.merge(m2["id"], m1["id"], "staff:reviewer")
        self.assertEqual(events.get(m2["id"])["status"], "merged")
        with self.assertRaises(ValueError):
            events.link(m2["id"], case["id"], "staff:reviewer")
        events.link(m1["id"], case["id"], "staff:reviewer")
        with self.assertRaises(ValueError):
            events.close(m1["id"], "staff:reviewer", "")
        events.close(m1["id"], "staff:reviewer", "已处理")
        self.assertEqual([l["action"] for l in events.logs(m1["id"])], ["创建", "并入事件", "关联案件", "关闭"])

    def test_patrol_creates_events_only(self):
        before_cases = db.one("SELECT COUNT(*) n FROM cases")["n"]
        before_viol = db.one("SELECT COUNT(*) n FROM c_violations")["n"]
        for i in range(6):
            for j in range(3):
                db.x("INSERT OR IGNORE INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)",
                     (f"P3CL{i}{j}", f"spam_acct_{i}", "加微信领红包兼职刷单日结，私聊有惊喜大礼包等你来拿", db.now()))
        r1 = events.patrol("system:test")
        self.assertGreaterEqual(r1["cluster"], 1)
        r2 = events.patrol("system:test")
        self.assertEqual(r2["cluster"], 0)  # 指纹去重
        self.assertEqual(db.one("SELECT COUNT(*) n FROM cases")["n"], before_cases)
        self.assertEqual(db.one("SELECT COUNT(*) n FROM c_violations")["n"], before_viol)
        self.assertTrue(all(e["mode"] == "active" for e in events.search(source="cluster")))

    def test_events_api_permissions(self):
        c = self.client
        body = {"subject_type": "user", "subject_id": "api-u", "description": "人工线索"}
        self.assertEqual(c.post("/admin/api/events", json=body, headers=headers("auditor")).status_code, 403)
        r = c.post("/admin/api/events", json=body, headers=headers("reviewer"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(c.post("/admin/api/events", json=body, headers=headers("reviewer")).status_code, 409)
        self.assertEqual(c.post("/admin/api/events", json={**body, "subject_type": "x"}, headers=headers("reviewer")).status_code, 400)
        self.assertEqual(c.post("/admin/api/events/patrol", headers=headers("reviewer")).status_code, 403)
        self.assertEqual(c.post("/admin/api/events/patrol", headers=headers("ops")).status_code, 200)
        self.assertEqual(c.get("/admin/api/events", headers=headers("labeler")).status_code, 403)
        self.assertIn("stats", c.get("/admin/api/events", headers=headers("auditor")).json())

    # ---------------- 角色与安全底线 ----------------
    def test_eight_roles_and_env(self):
        for r in ("admin", "governance_lead", "rule_manager", "model_manager", "reviewer", "qa", "ops", "auditor"):
            self.assertIn(r, rbac.ROLES)
            self.assertIn(r, rbac.ROLE_CN)
        self.assertFalse(rbac.can("auditor", "release.submit"))
        self.assertFalse(rbac.can("rule_manager", "release.approve"))
        self.assertFalse(rbac.can("reviewer", "release.production"))
        self.assertFalse(config.strict())
        self.assertFalse(config.real_execution())

    def test_auto_punish_still_off(self):
        cfg = rules.load_cfg()
        self.assertIsNot(cfg.get("auto_punish_authorized"), True)
        self.assertEqual(cfg.get("mode"), "human_confirm_all")
        self.assertFalse(cfg.get("auto_enabled_scenes"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
