"""Regression coverage for the Batch 1 trust boundaries."""
import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch1"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor")
) + ",reviewer2:reviewer:test-password-reviewer2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import community, config, db, decision, executions, main, ml, review, rules, staff_access, vectors


def headers(role):
    return {"X-Admin-Token": "test-admin-batch1" if role == "admin" else "test-password-" + role}


class BatchSecurity(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app, base_url="https://testserver")

    def add_case(self, suffix, scenario="harassment"):
        target = "P88" + suffix
        db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)",
             (target, "baozao_laoge", "本案证据供隔离测试 " + suffix, db.now()))
        case = rules.create_case("lu_xiaolu", None, target, "隔离测试", None, scenario)
        rules.update_case(case["id"], status="pending_review")
        return rules.get_case(case["id"])

    def test_roles_and_assignment(self):
        case = self.add_case("01")
        cid = case["id"]
        path = f"/admin/api/cases/{cid}"
        for r in ("labeler", "rule_manager", "model_manager", "ops", "auditor"):
            with self.subTest(r=r):
                self.assertEqual(self.client.get(path, headers=headers(r)).status_code, 403)
                self.assertEqual(self.client.get("/admin/api/sessions", headers=headers(r)).status_code, 403)
                self.assertEqual(self.client.get("/admin/api/community", headers=headers(r)).status_code, 403)
        self.assertEqual(self.client.get(path, headers=headers("admin")).status_code, 200)
        self.assertEqual(self.client.get(path, headers=headers("reviewer")).status_code, 404)
        self.assertEqual(self.client.post(path + "/dismiss", headers=headers("reviewer"), json={}).status_code, 404)
        self.client.put(f"/admin/api/assignments/case/{cid}", headers=headers("admin"),
                        json={"name": "reviewer"}).raise_for_status()
        self.assertEqual(self.client.get(path, headers=headers("reviewer")).status_code, 200)
        self.assertEqual(self.client.get(path, headers=headers("reviewer2")).status_code, 404)
        self.assertTrue(db.one("SELECT id FROM audit WHERE case_id=? AND actor=? AND action=?",
                               (cid, "staff:reviewer", "读取案件")))

    def test_session_cookie_expiry_revocation_and_origin(self):
        with patch.object(config, "APP_ENV", "production"), patch.object(config, "DEV_LOGIN", False):
            self.assertEqual(self.client.get("/admin/api/me", headers=headers("admin")).status_code, 401)
            login = self.client.post("/admin/api/login", json={"password": "test-admin-batch1"})
            self.assertEqual(login.status_code, 200)
            cookie = login.headers["set-cookie"].lower()
            self.assertTrue(all(a in cookie for a in ("httponly", "secure", "samesite=strict")))
            self.assertEqual(self.client.get("/admin/api/me").status_code, 200)
            self.assertEqual(self.client.post("/admin/api/logout", headers={"Origin": "https://example.invalid"}).status_code, 403)
            with patch.object(config, "ADMIN_TOKEN", "test-rotated-admin-credential"):
                self.assertEqual(self.client.get("/admin/api/me").status_code, 401)
            db.x("UPDATE staff_sessions SET expires_at=0")
            self.assertEqual(self.client.get("/admin/api/me").status_code, 401)
            self.client.post("/admin/api/login", json={"password": "test-admin-batch1"}).raise_for_status()
            self.client.post("/admin/api/logout").raise_for_status()
            self.assertEqual(self.client.get("/admin/api/me").status_code, 401)

    def test_login_rate_limit(self):
        with patch.dict(staff_access._ATTEMPTS, clear=True):
            for _ in range(10):
                self.assertEqual(self.client.post("/admin/api/login", json={"password": "wrong"}).status_code, 401)
            response = self.client.post("/admin/api/login", json={"password": "wrong"})
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response.headers)

    def test_production_fails_closed_without_wechat(self):
        with patch.object(config, "APP_ENV", "production"), patch.object(config, "WX_APPID", ""), patch.object(config, "WX_SECRET", ""):
            with self.assertRaises(RuntimeError):
                config.validate_http_config()
        with patch.object(config, "DEV_LOGIN", False):
            self.assertEqual(self.client.post("/api/login", json={"device_id": "testdevice888"}).status_code, 400)
            token = main.sign("dev_testdevice888")
            self.assertEqual(self.client.get("/api/messages", headers={"Authorization": "Bearer " + token}).status_code, 401)

    def test_user_token_expiry(self):
        with patch.object(main.time, "time", return_value=0):
            token = main.sign("wx_user")
        self.assertEqual(self.client.get("/api/messages", headers={"Authorization": "Bearer " + token}).status_code, 401)

    def test_failed_compensation_is_retried_without_execution(self):
        case = self.add_case("02")
        cid, target = case["id"], case["target_id"]
        with patch.object(rules, "recompute_user", side_effect=RuntimeError("test")):
            self.assertFalse(rules.execute(cid, "R-HARASS", "remove_content", "staff:admin"))
        entry = executions.of_case(cid)[-1]
        self.assertEqual(entry["status"], "compensation_pending")
        self.assertTrue(all(v["case_id"] != cid for v in community.violations(case["accused"])))
        self.assertFalse(community.get_content(target)["hidden"])
        self.assertFalse(rules.execute(cid, "R-HARASS", "remove_content", "staff:admin", from_status=("executing",)))
        self.assertIn(cid, executions.recover()["compensated"])
        self.assertEqual(rules.get_case(cid)["status"], "pending_review")
        self.assertEqual(executions.of_case(cid)[-1]["status"], "compensated")

    def test_auto_gate_checks_rule_scene_and_persistent_pause(self):
        case = self.add_case("03")
        cfg = rules.load_cfg()
        verdict = {"rule_id": "R-HARASS", "confidence": 0.99, "evidence": [1]}
        verified = {"passed": True}
        scoped = {**cfg, "mode": "auto_light", "auto_punish_authorized": True, "auto_enabled_scenes": {"spam": 0.8}}
        with patch.object(rules, "load_cfg", return_value=scoped):
            self.assertFalse(review.gate(case, verdict, verified, "execute", "warn")["allow"])
        try:
            rules.set_pause(True, "staff:ops", "test")
            self.assertFalse(review.gate(case, {}, verified, "dismiss")["allow"])
            rules.save_cfg(cfg)
            self.assertTrue(rules.load_cfg()["auto_actions_paused"])
        finally:
            rules.set_pause(False, "staff:ops", "reset fixture")

    def test_high_risk_protection_survives_evidence_timeout(self):
        case = self.add_case("04", "privacy")
        target = case["target_id"]
        community.hide_content(target, "test")
        rules.update_case(case["id"], status="needs_evidence", actions={
            "protect_hidden": [target], "protect": {"until": "2001-01-01 00:00:00"},
            "evidence_deadline": "2001-01-01 00:00:00",
        })
        rules.sweep("2030-01-01 00:00:00")
        self.assertEqual(rules.get_case(case["id"])["status"], "pending_review")
        self.assertTrue(community.get_content(target)["hidden"])
        self.assertTrue(rules.dismiss(case["id"], "staff:admin", "完成复核"))
        self.assertFalse(community.get_content(target)["hidden"])

    def test_model_release_and_retirement(self):
        m = ml.ContentModel().fit(["明显测试违规", "普通正常文本"] * 2, [{"any"}, set()] * 2, ["any"])
        manifest = {"synthetic_only": False, "dataset": {"source": "verified_real", "sha256": "0" * 64},
                    "evaluation": {"temporal_holdout": True, "passed": True}}
        ver = ml.save_model("content", m, manifest)
        fn = ml.MODEL_DIR / "content" / ver / "meta.json"
        pin = hashlib.sha256(fn.read_bytes()).hexdigest()
        with patch.object(config, "APP_ENV", "production"):
            with self.assertRaises(ValueError):
                ml.set_status("content", ver, "active", "staff:admin")
            with patch.dict(os.environ, {"MODEL_APPROVED_MANIFESTS": pin}):
                ml.set_status("content", ver, "active", "staff:admin")
                self.assertTrue(ml.infer(0, {}, "明显测试违规")["enforced"])
                ml.set_status("content", ver, "retired", "staff:admin")
                self.assertEqual(ml.load("content"), (None, None))
        self.assertFalse(ml.infer(0, {}, "明显测试违规")["enforced"])

    def test_shadow_signal_cannot_change_live_path(self):
        result = decision.decide({"kind": "report"}, {"text_len": 12, "target_has_text": True},
                                 {"next": "investigate"},
                                 {"ml_scores": {"any": 0.01}, "ml_status": {"content": {"status": "shadow"}}},
                                 {"vec_normal_sim": 0.99}, {"fusion": {"shadow_signals": False}})
        self.assertEqual(result["shadow_path"], "vector_assist")
        self.assertEqual(result["enforced_path"], "llm_deep")

    def test_import_and_revocation_are_excluded_from_routing(self):
        text = "仅供验证知识出处的测试文本"
        row_id = self.client.post("/admin/api/vectors", headers=headers("admin"),
                                  json={"kb": "violation", "text": text}).json()["id"]
        self.assertEqual(db.one("SELECT status FROM vec_items WHERE id=?", (row_id,))["status"], "pending")
        vectors.set_status(row_id, "active", "staff:admin")
        self.assertFalse(any(row["kb"] == "violation" for row in vectors.signals(text)["vec_top"]))
        case = self.add_case("05")
        cid = case["id"]
        rules.update_case(cid, status="executed", decided_by="staff:admin")
        linked = vectors.add("violation", text, data_source="staff_decided", source_case=cid)
        self.assertEqual(vectors.signals(text)["vec_top"][0]["source_case"], cid)
        rules.revoke(cid, "staff:admin", "test")
        self.assertFalse(any(row["source_case"] == cid for row in vectors.signals(text)["vec_top"]))
        with self.assertRaises(ValueError):
            vectors.set_status(linked, "active", "staff:admin")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BatchSecurity)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
