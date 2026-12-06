"""Regression coverage for the Batch 1 trust boundaries."""
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch1"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa")
) + ",reviewer2:reviewer:test-password-reviewer2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import community, config, db, decision, executions, labels, main, ml, rbac, review, rules, staff_access, vectors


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

    def test_labeler_detail_is_scoped_masked_and_supports_second_vote(self):
        case = self.add_case("08")
        cid = case["id"]
        db.x("UPDATE c_posts SET content=? WHERE id=?", ("目标讨论 13800138000", case["target_id"]))
        rules.update_case(cid, status="dismissed", snapshot=rules.snapshot(case))
        db.x("UPDATE c_posts SET content=? WHERE id=?", ("后续正文", case["target_id"]))
        url = f"/admin/api/labels/case/{cid}"
        self.assertEqual(self.client.get(f"/admin/api/cases/{cid}", headers=headers("labeler")).status_code, 403)
        self.assertEqual(self.client.get(url, headers=headers("model_manager")).status_code, 403)
        first = self.client.get(url, headers=headers("labeler"))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(set(first.json()), {"id", "no", "scenario", "target_kind", "evidence",
                                             "can_label", "can_arbitrate", "options", "votes"})
        self.assertEqual(first.json()["evidence"], "目标讨论 [手机号]")
        self.client.post(url, headers=headers("labeler"), json={"label": "violation", "note": "私人注记"}).raise_for_status()
        self.assertEqual(self.client.get(url, headers=headers("labeler")).status_code, 404)
        self.assertNotIn(cid, [row["id"] for row in self.client.get("/admin/api/labels/queue?kind=need_second",
                                                                 headers=headers("labeler")).json()["items"]])
        second = self.client.get(url, headers=headers("reviewer")).json()
        self.assertTrue(second["can_label"])
        self.assertEqual(second["votes"], [])
        self.client.post(url, headers=headers("reviewer"), json={"label": "no_violation"}).raise_for_status()
        self.assertFalse(self.client.get(url, headers=headers("reviewer")).is_success)
        arb = self.client.get(url, headers=headers("reviewer2")).json()
        self.assertTrue(arb["can_arbitrate"])
        self.assertEqual(set(arb["votes"]), {"violation", "no_violation"})
        self.client.post(url + "/arbitrate", headers=headers("reviewer2"), json={"label": "violation"}).raise_for_status()
        exported = next(row for row in labels.export() if row["case_id"] == cid)
        self.assertEqual(exported["text"], "目标讨论 [手机号]")
        rules.update_case(cid, status="revoked")
        self.assertFalse(any(r["case_id"] == cid for r in labels.export()))

    def test_ineligible_and_legacy_labels_never_export(self):
        case = self.add_case("09")
        cid = case["id"]
        url = f"/admin/api/labels/case/{cid}"
        rules.update_case(cid, snapshot=rules.snapshot(case))
        for ident in (cid, 999999):
            with self.assertRaises(ValueError):
                labels.add(ident, "violation", "staff:labeler")
        self.assertEqual(self.client.get(url, headers=headers("labeler")).status_code, 404)
        self.assertEqual(self.client.post(url, json={"label": "violation"}, headers=headers("labeler")).status_code, 400)
        # Legacy rows can exist from before the eligibility fix.
        for ident in (cid, 999999):
            for name in ("staff:a", "staff:b"):
                db.x("INSERT INTO labels(case_id,label,data_source,labeler,round) VALUES(?,?,?,?,?)",
                     (ident, "violation", "human_labeled", name, "first"))
        for status in ("pending_review", "closed_insufficient", "appealed"):
            rules.update_case(cid, status=status)
            self.assertFalse(any(r["case_id"] in (cid, 999999) for r in labels.export(include_synthetic=True)))
        rules.update_case(cid, kind="appeal", status="dismissed")
        with self.assertRaises(ValueError):
            labels.add(cid, "violation", "staff:labeler")
        self.assertFalse(any(r["case_id"] == cid for r in labels.export()))

    def test_label_snapshot_preserves_private_message_after_platform_edit(self):
        target_id = "M8890"
        db.x("INSERT INTO c_messages(id,sender,receiver,content,created_at) VALUES(?,?,?,?,?)",
             (target_id, "baozao_laoge", "lu_xiaolu", "联系 audit_private@example.test", db.now()))
        case = rules.create_case("lu_xiaolu", None, target_id, "隔离测试", None, "harassment")
        cid = case["id"]
        rules.update_case(cid, status="dismissed", snapshot=rules.snapshot(case))
        db.x("UPDATE c_messages SET content=? WHERE id=?", ("后续改写", target_id))

        self.assertIn(cid, {r["id"] for r in labels.queue("need_first")})
        url = f"/admin/api/labels/case/{cid}"
        detail = self.client.get(url, headers=headers("labeler"))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["target_kind"], "message")
        self.assertEqual(detail.json()["evidence"], "联系 [邮箱]")
        self.assertNotIn("baozao_laoge", detail.text)
        self.client.post(url, headers=headers("labeler"), json={"label": "no_violation"}).raise_for_status()
        self.client.post(url, headers=headers("reviewer"), json={"label": "no_violation"}).raise_for_status()
        self.assertEqual(next(r for r in labels.export() if r["case_id"] == cid)["text"], "联系 [邮箱]")

    def test_label_snapshot_accepts_saved_post_history_with_blank_current_version(self):
        case = self.add_case("91")
        cid, target_id = case["id"], case["target_id"]
        db.x("UPDATE c_posts SET content=? WHERE id=?", (" ", target_id))
        db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)",
             (target_id, "旧帖 13800138000", db.now()))
        rules.update_case(cid, status="dismissed", snapshot=rules.snapshot(case))
        detail = self.client.get(f"/admin/api/labels/case/{cid}", headers=headers("labeler"))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["evidence"], "旧帖 [手机号]")
        self.assertEqual(labels.evidence_text(rules.get_case(cid)), detail.json()["evidence"])

    def test_invalid_or_unsupported_snapshots_cannot_enter_labeling_or_export(self):
        account_case = rules.create_case("lu_xiaolu", None, "baozao_laoge", "隔离测试", None, "harassment")
        account_snapshot = rules.snapshot(account_case)
        self.assertEqual(account_case["target_kind"], "user")
        self.assertEqual(account_snapshot["accused"]["username"], account_case["target_id"])
        invalid = [(account_case, account_snapshot)]
        for i, make_snapshot in enumerate((
            lambda target: None,
            lambda target: "{broken",
            lambda target: "[]",
            lambda target: {"content": ["not an object"]},
            lambda target: {"content": {"id": "P9999", "content": "别的目标"}},
            lambda target: {"content": {"id": target, "content": "   "}},
            lambda target: {"content": {"id": target, "content": 123}},
            lambda target: {"content": {"id": target, "content": "正文"}, "edits": ["broken"]},
        ), 92):
            case = self.add_case(str(i))
            invalid.append((case, make_snapshot(case["target_id"])))
        for case, snapshot in invalid:
            cid = case["id"]
            with self.subTest(case_id=cid):
                db.x("UPDATE cases SET status='dismissed', snapshot=? WHERE id=?",
                     (json.dumps(snapshot, ensure_ascii=False) if isinstance(snapshot, dict) else snapshot, cid))
                url = f"/admin/api/labels/case/{cid}"
                self.assertIsNone(labels.labelable_case(cid))
                self.assertNotIn(cid, {r["id"] for r in labels.queue("need_first")})
                self.assertEqual(self.client.get(url, headers=headers("labeler")).status_code, 404)
                self.assertEqual(self.client.get(url, headers=headers("admin")).status_code, 404)
                self.assertEqual(self.client.post(url, json={"label": "violation"}, headers=headers("labeler")).status_code, 400)
                self.assertEqual(self.client.post(url + "/arbitrate", json={"label": "violation"},
                                                  headers=headers("reviewer")).status_code, 400)
                self.assertEqual(labels.of_case(cid), [])

                # Simulate previously stored votes to test export independently of new submissions.
                for name in ("staff:legacy1", "staff:legacy2"):
                    db.x("INSERT INTO labels(case_id,label,data_source,labeler,round) VALUES(?,?,?,?,?)",
                         (cid, "violation", "human_labeled", name, "first"))
                self.assertFalse(any(row["case_id"] == cid for row in labels.export(include_synthetic=True)))

    def test_synthetic_and_uncertain_labels_stay_out_of_training_exports(self):
        case = self.add_case("10")
        cid = case["id"]
        rules.update_case(cid, status="dismissed", snapshot=rules.snapshot(case), data_source="synthetic")
        labels.add(cid, "violation", "staff:fake1")
        labels.add(cid, "violation", "staff:fake2")
        self.assertFalse(any(r["case_id"] == cid for r in labels.export()))
        self.assertEqual(next(r for r in labels.export(include_synthetic=True) if r["case_id"] == cid)["data_source"], "synthetic")
        uncertain = self.add_case("11")
        uid = uncertain["id"]
        rules.update_case(uid, status="closed_insufficient", snapshot=rules.snapshot(uncertain))
        with self.assertRaises(ValueError):
            labels.add(uid, "violation", "staff:fake1")
        labels.add(uid, "uncertain", "staff:fake1")
        labels.add(uid, "uncertain", "staff:fake2")
        self.assertFalse(any(r["case_id"] == uid for r in labels.export(include_synthetic=True)))

    def test_get_permission_matrix_covers_every_management_route(self):
        all_staff = set(rbac.ROLES)
        matrix = {}

        def permit(roles, paths):
            for path in paths.split():
                matrix["/admin/api/" + path] = set(roles.split()) if roles else all_staff

        permit("", "me dashboard roles stats")
        permit("admin reviewer", "sessions sessions/{sid} tickets tickets/{tid} cases cases/{cid} routing/{cid}")
        permit("admin", "corrections community eval/runs eval/runs/{name} eval/runs/{name}/rows eval/runs/{name}/sample/{sid}")
        permit("admin reviewer rule_manager model_manager", "knowledge knowledge/{name} search")
        permit("admin rule_manager", "rules assets-export")
        permit("admin reviewer rule_manager auditor", "registry registry/{rule_id}/versions")
        permit("admin auditor ops", "audit")
        permit("admin reviewer rule_manager governance_lead", "assets assets/{aid}/history")
        permit("admin rule_manager model_manager auditor", "features")
        permit("admin rule_manager model_manager", "vectors vectors/{kb} vectors-search experiments")
        permit("admin model_manager auditor", "ml-backends models")
        permit("admin model_manager", "models-inferences anomalies labels/export")
        permit("admin labeler reviewer model_manager", "labels/queue")
        permit("admin labeler reviewer", "labels/case/{cid}")
        permit("admin reviewer model_manager", "labels/hard")
        permit("admin model_manager auditor ops", "llm/costs")
        permit("admin model_manager auditor ops", "data/batches")
        permit("admin model_manager", "data/records")
        permit("admin labeler reviewer", "data/records/{rid}")
        permit("admin labeler reviewer model_manager", "data/label-queue")
        permit("admin reviewer model_manager", "data/quality")
        permit("admin model_manager auditor", "datasets datasets/{did} evaluations")
        permit("admin governance_lead rule_manager model_manager auditor ops", "governance/objects governance/objects/{oid}")
        permit("admin governance_lead auditor", "governance/changes")
        permit("admin", "grants")
        permit("admin governance_lead reviewer rule_manager auditor",
               "events events/{eid} plan-ab/reviews plan-ab/reviews/{no}")
        permit("admin governance_lead rule_manager model_manager auditor", "capabilities")
        permit("admin rule_manager", "rules/palette")
        permit("admin model_manager auditor", "training/jobs training/jobs/{jid}")
        permit("admin rule_manager model_manager", "kb/overview kb/evals")
        permit("admin model_manager auditor ops", "llm/governance")
        permit("admin governance_lead rule_manager model_manager auditor", "workflows/catalog workflows/runs fusion/overview")
        permit("admin reviewer", "cases/{cid}/decisions")
        permit("admin governance_lead rule_manager reviewer auditor", "penalty/overview")
        permit("admin governance_lead ops auditor", "executions")
        permit("admin governance_lead reviewer qa", "review/queue review/overview")
        permit("admin governance_lead", "review/cases/{cid}/suggest")
        permit("admin reviewer", "review/cases/{cid}/votes appeals/{cid}/context")
        permit("admin governance_lead qa auditor", "qa/samples")
        permit("admin governance_lead qa rule_manager model_manager auditor", "corrections/candidates")
        permit("admin rule_manager model_manager", "strategy-experiments")
        permit("admin model_manager auditor", "golden golden/leakage")
        permit("admin governance_lead rule_manager model_manager ops auditor qa",
               "cockpit cockpit/trend cockpit/drill cockpit/alerts metrics/dictionary")
        permit("admin", "scopes")
        permit("admin governance_lead ops auditor", "dr/status")
        permit("admin governance_lead ops auditor", "ops/settings")
        permit("admin governance_lead ops", "alerts/channels")
        permit("admin governance_lead ops auditor", "platforms platforms/outbox")
        schema_paths = main.app.openapi()["paths"]
        self.assertEqual(set(matrix), {path for path, route in schema_paths.items() if path.startswith("/admin/api/") and "get" in route})

        case = self.add_case("12")
        cid = case["id"]
        rules.update_case(cid, status="dismissed", snapshot=rules.snapshot(case))
        uid = "test_synthetic_matrix_user"
        db.ensure_user(uid)
        sid = db.current_session(uid)["id"]
        tid = db.create_ticket(uid, sid, "other", "测试", "测试")["id"]
        for kind, ident in (("case", cid), ("session", sid), ("ticket", tid)):
            self.client.put(f"/admin/api/assignments/{kind}/{ident}", headers=headers("admin"),
                            json={"name": "reviewer"}).raise_for_status()
        from app import datasets, ingest, sample_labels
        ingest.run(ingest.MockConnector(), "test")
        valid = [r["id"] for r in db.q("SELECT id FROM ingest_records WHERE status='valid' ORDER BY id")]
        for name in ("staff:matrix1", "staff:matrix2"):
            sample_labels.add(valid[0], "violation", name)
        did = datasets.create("matrix", "synthetic", "test")["id"]
        rid = valid[1]
        from app import events, lifecycle, platforms
        platforms.create("matrix-ab", "Matrix AB", "test")
        plan_b_event = events.add("active", "plan_b_alert", "other", "matrix-ab-event",
                                  {"plan": "human"}, "test", platform="matrix-ab")
        oid = lifecycle.create("rule_tree", "matrix-test", {"when": {"all": []}, "actions": []}, "test")["id"]             if "rule_tree" in lifecycle.VALIDATORS else lifecycle.create("experiment", "matrix-test", {}, "test")["id"]
        eid = events.add("passive", "manual", "user", "matrix-user", {"description": "测试"}, "test")["id"]
        knowledge_name = next(config.KNOWLEDGE_DIR.glob("*.md")).name
        summary = config.DATA_DIR / "eval" / "runs" / "audit-matrix"
        summary.mkdir(parents=True)
        (summary / "summary.json").write_text('{"meta": {"samples": "nonexistent-audit-sample.jsonl"}}', encoding="utf-8")
        (summary / "results.jsonl").write_text("", encoding="utf-8")
        from app import training  # noqa: F401  （建表）
        jid = db.x("INSERT INTO training_jobs(algo,status,created_by,created_at) VALUES('majority','failed','test',?)", (db.now(),))
        for pattern, allowed in matrix.items():
            url = pattern.format(jid=jid, cid=cid, sid=1 if "/sample/" in pattern else sid, tid=tid, aid=1,
                                 name="audit-matrix" if "/eval/" in pattern else knowledge_name,
                                 rule_id="R3-SPAM", kb="policy", rid=rid, did=did, oid=oid, eid=eid,
                                 no=plan_b_event["no"])
            params = {"q": "社区"} if pattern in ("/admin/api/search", "/admin/api/vectors-search") else {}
            if "/plan-ab/reviews" in pattern:
                params["platform"] = "matrix-ab"
            self.assertEqual(self.client.get(url, params=params).status_code, 401, url)
            for role in all_staff:
                with self.subTest(path=pattern, role=role):
                    status = 403 if role not in allowed else 404 if "/sample/" in pattern else 200
                    self.assertEqual(self.client.get(url, params=params, headers=headers(role)).status_code, status)

    def test_cost_and_registry_redaction_cover_secondary_dashboard_paths(self):
        for role in ("labeler", "reviewer", "rule_manager"):
            self.assertIsNone(self.client.get("/admin/api/dashboard", headers=headers(role)).json()["llm"])
        for role in ("admin", "model_manager", "ops", "auditor"):
            self.assertIsInstance(self.client.get("/admin/api/dashboard", headers=headers(role)).json()["llm"], list)
        fake = {"models": {"content": {"active": None, "versions": [{"version": "v1", "status": "shadow",
                 "synthetic_only": True, "history": ["private"]}]}}}
        with patch.object(ml, "registry", return_value=fake):
            result = self.client.get("/admin/api/models", headers=headers("auditor")).json()
        self.assertEqual(result["models"]["content"]["versions"][0], {"version": "v1", "status": "shadow", "synthetic_only": True})

    def test_policy_search_does_not_disclose_private_corrections(self):
        needle = "auditpolicyprivatesearch765"
        db.x("INSERT INTO corrections(question,answer,enabled) VALUES(?,?,1)", (needle, "隔离客服资料"))
        main.INDEX.reload()
        for role in ("reviewer", "rule_manager", "model_manager"):
            rows = self.client.get("/admin/api/search", params={"q": needle}, headers=headers(role)).json()
            self.assertEqual(rows, [])
        rows = self.client.get("/admin/api/search", params={"q": needle}, headers=headers("admin")).json()
        self.assertEqual(rows[0]["source"], "客服纠错")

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
        # V2.1（Aris 2026-12-06 批准通用身份认证）：微信变为可选接入方式；生产不配微信也能启动，
        # 但只配一半仍然拒绝启动，且设备登录在生产里依然不可用。
        with patch.object(config, "APP_ENV", "production"), patch.object(config, "WX_APPID", ""), patch.object(config, "WX_SECRET", ""),                 patch.object(config, "ADMIN_TOKEN", "x" * 20):
            config.validate_http_config()
        with patch.object(config, "APP_ENV", "production"), patch.object(config, "WX_APPID", "wx123"), patch.object(config, "WX_SECRET", ""):
            with self.assertRaises(RuntimeError):
                config.validate_http_config()
        with patch.object(config, "DEV_LOGIN", False), patch.object(config, "WX_APPID", ""), patch.object(config, "WX_SECRET", ""):
            r = self.client.post("/api/login", json={"device_id": "testdevice888"})
            self.assertEqual(r.status_code, 400)
            self.assertIn("platform_token", r.json()["detail"])
        with patch.object(config, "DEV_LOGIN", False):
            self.assertEqual(self.client.post("/api/login", json={"device_id": "testdevice888"}).status_code, 400)
            token = main.sign("dev_testdevice888")
            self.assertEqual(self.client.get("/api/messages", headers={"Authorization": "Bearer " + token}).status_code, 401)

    def test_user_token_expiry(self):
        with patch.object(main.time, "time", return_value=0):
            token = main.sign("wx_user")
        self.assertEqual(self.client.get("/api/messages", headers={"Authorization": "Bearer " + token}).status_code, 401)

    def exercise_compensation_failure(self, step, suffix):
        case = self.add_case(suffix)
        cid, target = case["id"], case["target_id"]
        accused = case["accused"]
        run = executions.Execution(cid, f"recovery-{suffix}", "execute", "staff:admin")
        run.step("hide", content_id=target, was_hidden=False)
        community.hide_content(target, "原处罚")
        run.step("violation", penalty="ban", rule="R-HARASS")
        community.add_violation(accused, "R-HARASS", "ban", "test", cid)
        run.step("recompute", user=accused)
        rules.recompute_user(accused)
        before = community.get_user(accused)["status"]
        rules.update_case(cid, status="executing", actions={"hidden": [target]})

        real_revoke, real_hide = community.revoke_violations, community.unhide_content
        real_recompute = rules.recompute_user

        def fail_after(fn):
            def apply(*args, **kwargs):
                fn(*args, **kwargs)
                raise RuntimeError("fault after the SQLite write")
            return apply

        with patch.object(community, "revoke_violations", side_effect=fail_after(real_revoke) if step == "violation" else real_revoke), \
             patch.object(community, "unhide_content", side_effect=fail_after(real_hide) if step == "hide" else real_hide) as hide, \
             patch.object(rules, "recompute_user", side_effect=fail_after(real_recompute) if step == "recompute" else real_recompute) as recompute:
            self.assertEqual(executions.compensate(run.id), [])
            self.assertEqual(hide.call_count, 0 if step == "violation" else 1)
            self.assertEqual(recompute.call_count, 1 if step == "recompute" else 0)

        entry = executions.of_case(cid)[-1]
        self.assertEqual((entry["status"], entry["error"]), ("compensation_pending", step))
        self.assertFalse(any(item.get("compensated") for item in entry["steps"]))
        self.assertEqual(rules.get_case(cid)["status"], "executing")
        self.assertTrue(community.get_content(target)["hidden"])
        self.assertEqual(community.get_user(accused)["status"], before)
        self.assertEqual(sum(v["case_id"] == cid for v in community.violations(accused)), 1)
        self.assertFalse(rules.execute(cid, "R-HARASS", "ban", "staff:admin", from_status=("executing",)))

        self.assertIn(cid, executions.recover()["compensated"])
        self.assertEqual(rules.get_case(cid)["status"], "pending_review")
        self.assertFalse(community.get_content(target)["hidden"])
        self.assertFalse(any(v["case_id"] == cid for v in community.violations(accused)))
        self.assertNotEqual(community.get_user(accused)["status"], before)
        self.assertEqual(executions.of_case(cid)[-1]["status"], "compensated")
        self.assertEqual(executions.compensate(run.id), [])

    def test_violation_failure_blocks_visibility_restore(self):
        self.exercise_compensation_failure("violation", "02")

    def test_hide_failure_rolls_back_compensation(self):
        self.exercise_compensation_failure("hide", "06")

    def test_recompute_failure_rolls_back_compensation(self):
        self.exercise_compensation_failure("recompute", "07")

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
        with self.assertRaises(ValueError):  # V2 No.008：新增人不能审核自己的条目
            vectors.set_status(row_id, "active", "staff:admin")
        vectors.set_status(row_id, "active", "staff:governance_lead")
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
