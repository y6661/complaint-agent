"""V2 Batch 7：审核调度 / 分级复核 / 独立申诉 / 质检与纠错（No.013）、黄金集与策略实验（No.014）、
驾驶舱与告警（No.015）、数据范围与容灾（No.016）。

全部用合成数据，不调用大模型，不访问网络，不改变自动处罚开关。
"""
import datetime as dt
import json
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch7"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                                         "governance_lead", "qa")) + \
    ",reviewer2:reviewer:test-password-reviewer2,reviewer3:reviewer:test-password-reviewer3,admin2:admin:test-password-admin2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""

from fastapi.testclient import TestClient

from app import cockpit, datasets, db, dr, evaluation, experiments, ingest, kpi, lifecycle, main, rbac, reviewops, rules  # noqa: E402
from app import community as cm  # noqa: E402
from app import sample_labels, staff_access, training  # noqa: E402

N = [0]


def setUpModule():
    # 这些是 Batch 7 的旧用例，测的是审核 / 质检 / 驾驶舱本身，不是发布门禁：显式关闭实验门禁。
    # 门禁开启时的行为在 test_batch8_decisions 里测。
    cfg = rules.load_cfg()
    cfg["release_requires_experiment"] = False
    rules.save_cfg(cfg)


def headers(name):
    return {"X-Admin-Token": "test-admin-batch7" if name == "admin" else "test-password-" + name}


def can_of(role):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(role, p)


def publish(kind, key, spec, to="production", creator="staff:admin", role="admin"):
    o = lifecycle.create(kind, key, spec, creator, "测试")
    steps = ["testing", "review", "shadow", "canary", "production"]
    for st in steps[: steps.index(to) + 1]:
        approver = st in ("shadow", "canary", "production")
        lifecycle.transition(o["id"], st, "staff:governance_lead" if approver else creator,
                             can_of("governance_lead" if approver else role), "测试", canary_percent=10)
    return lifecycle.get(o["id"])


def new_case(scenario="spam", status="pending_review", author=None, **fields):
    N[0] += 1
    pid = f"P97{N[0]:03d}"
    db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", (pid, author or f"b7_author{N[0]}", "测试内容", db.now()))
    c = rules.create_case("lu_xiaolu", None, pid, "测试举报", None, scenario)
    rules.update_case(c["id"], status=status, final_rule=fields.pop("final_rule", "R-SPAM"),
                      final_penalty=fields.pop("final_penalty", "remove_content"), **fields)
    return rules.get_case(c["id"])


def assign(client, cid, name):
    client.put(f"/admin/api/assignments/case/{cid}", headers=headers("admin"), json={"name": name}).raise_for_status()


class Review(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_default_policy_keeps_single_review(self):
        c = new_case()
        assign(self.client, c["id"], "reviewer")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("reviewer"), json={"reason": "测试"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("pending", r.json())
        self.assertEqual(rules.get_case(c["id"])["status"], "executed")
        self.assertEqual(reviewops.policy()["source"], "default")

    def test_queue_priority_sla_and_assignment(self):
        normal = new_case("spam")
        high = new_case("fraud")
        old = new_case("spam")
        db.x("UPDATE cases SET created_at=? WHERE id=?", ((dt.datetime.now() - dt.timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"), old["id"]))
        q = {x["id"]: x for x in reviewops.queue()}
        self.assertEqual(q[high["id"]]["risk"], "high")
        self.assertGreater(q[high["id"]]["score"], q[normal["id"]]["score"])
        self.assertTrue(q[old["id"]]["overdue"])
        self.assertGreater(q[old["id"]]["score"], q[normal["id"]]["score"], "超时老化提高优先级")
        names = [s["name"] for s in reviewops.suggest(normal["id"])]
        self.assertTrue({"reviewer", "reviewer2", "reviewer3"} <= set(names))
        done = reviewops.auto_assign("staff:admin", 3)
        self.assertTrue(done and all(d["name"].startswith("reviewer") for d in done))
        self.assertTrue(db.one("SELECT 1 FROM audit WHERE action='分配审核' AND detail LIKE '%smart_schedule%'"))
        r = self.client.get("/admin/api/review/queue", headers=headers("reviewer")).json()
        self.assertTrue(all(x["assignee"] == "reviewer" for x in r["items"]), "审核员只看到分给自己的任务")

    def test_double_blind_review_and_arbitration(self):
        o = publish("review_policy", "default", {"double_review": {"scenarios": ["spam_double"]}})
        try:
            with self.assertRaises(ValueError):
                lifecycle.create("review_policy", "default", {"escalate_high_risk_to": "reviewer"}, "staff:admin")
            c = new_case("spam_double")
            self.assertEqual(reviewops.tier(c), "double")
            assign(self.client, c["id"], "reviewer")
            r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("reviewer"), json={"reason": "初审"})
            self.assertEqual(r.json()["pending"]["stage"], "need_second")
            self.assertEqual(rules.get_case(c["id"])["status"], "pending_review", "第一人意见不执行")
            r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("reviewer"), json={})
            self.assertEqual(r.status_code, 403, "同一人不能投两次")
            assign(self.client, c["id"], "reviewer2")
            v = self.client.get(f"/admin/api/review/cases/{c['id']}/votes", headers=headers("reviewer2")).json()
            self.assertTrue(v["blind"])
            self.assertEqual(v["votes"], [], "盲审：第二人看不到第一人的意见")
            r = self.client.post(f"/admin/api/cases/{c['id']}/dismiss", headers=headers("reviewer2"), json={"reason": "不违规"})
            self.assertEqual(r.json()["pending"]["stage"], "need_arbitration")
            self.assertEqual(rules.get_case(c["id"])["status"], "pending_review")
            r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin"), json={"reason": "仲裁"})
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("pending", r.json())
            self.assertEqual(rules.get_case(c["id"])["status"], "executed")
            self.assertEqual([v["round"] for v in reviewops._votes(c["id"])], ["first", "second", "arbitration"])
            # 一致时第二人直接执行
            c2 = new_case("spam_double")
            assign(self.client, c2["id"], "reviewer")
            self.client.post(f"/admin/api/cases/{c2['id']}/dismiss", headers=headers("reviewer"), json={"reason": "a"})
            assign(self.client, c2["id"], "reviewer3")
            self.client.post(f"/admin/api/cases/{c2['id']}/dismiss", headers=headers("reviewer3"), json={"reason": "b"})
            self.assertEqual(rules.get_case(c2["id"])["status"], "dismissed")
        finally:
            lifecycle.pause("review_policy", "default", True, "staff:governance_lead", "测试收尾")
        self.assertEqual(reviewops.policy()["source"], "default")
        _ = o

    def test_escalation_requires_admin(self):
        publish("review_policy", "default", {"escalate_high_risk_to": "admin"})
        try:
            c = new_case("fraud")
            assign(self.client, c["id"], "reviewer")
            r = self.client.post(f"/admin/api/cases/{c['id']}/dismiss", headers=headers("reviewer"), json={})
            self.assertEqual(r.status_code, 403)
            r = self.client.post(f"/admin/api/cases/{c['id']}/dismiss", headers=headers("admin"), json={})
            self.assertEqual(r.json()["pending"]["stage"], "need_second", "高危案件强制双人独立盲审")
            r = self.client.post(f"/admin/api/cases/{c['id']}/dismiss", headers=headers("admin2"), json={})
            self.assertNotIn("pending", r.json())
            self.assertEqual(rules.get_case(c["id"])["status"], "dismissed")
        finally:
            lifecycle.pause("review_policy", "default", True, "staff:governance_lead", "测试收尾")


class Appeals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def _executed(self, penalty="mute_1d"):
        c = new_case("spam", final_penalty=penalty)
        self.assertTrue(rules.execute(c["id"], "R-SPAM", penalty, "staff:reviewer", "测试"))
        return rules.get_case(c["id"])

    def test_original_decider_cannot_review_and_outcomes(self):
        orig = self._executed()
        ap = rules.create_appeal(orig, None, "我冤枉", None)
        self.assertEqual(rules.get_case(ap["id"])["snapshot"]["original"]["final_penalty"], "mute_1d", "申诉保存原案快照")
        with self.assertRaises(PermissionError):
            rules.resolve_appeal(ap["id"], "staff:reviewer", False, "维持", "uphold")
        assign(self.client, ap["id"], "reviewer")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer"), json={"outcome": "uphold"})
        self.assertEqual(r.status_code, 403)
        ctx = reviewops.appeal_context(ap["id"])
        self.assertIn("staff:reviewer", ctx["excluded_reviewers"])
        self.assertNotIn("reviewer", [s["name"] for s in reviewops.suggest(ap["id"])])
        # 要求补充证据 → 再部分撤销
        assign(self.client, ap["id"], "reviewer2")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer2"),
                             json={"outcome": "need_evidence", "reason": "请提供上下文"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rules.get_case(ap["id"])["status"], "needs_evidence")
        self.assertEqual(self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer2"),
                                          json={"outcome": "partial", "penalty": "warn"}).status_code, 403, "撤销需要 admin")
        with self.assertRaises(ValueError):
            rules.resolve_appeal(ap["id"], "staff:admin", True, "x", "partial", "mute_7d")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("admin"),
                             json={"outcome": "partial", "penalty": "warn", "reason": "情节较轻"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(rules.get_case(ap["id"])["status"], "partial")
        o2 = rules.get_case(orig["id"])
        self.assertEqual((o2["status"], o2["final_penalty"]), ("executed", "warn"))
        vs = [v for v in cm.violations(orig["accused"], include_revoked=True) if v["case_id"] == orig["id"]]
        self.assertEqual(sorted((v["penalty"], v["revoked"]) for v in vs), [("mute_1d", 1), ("warn", 0)])
        self.assertFalse(cm.get_content(orig["target_id"])["hidden"], "改为警告后内容恢复")
        k = db.one("SELECT * FROM correction_candidates WHERE source='appeal' AND source_id=?", (ap["id"],))
        self.assertEqual(k["status"], "open")

    def test_full_revoke(self):
        orig = self._executed("remove_content")
        ap = rules.create_appeal(orig, None, "误判", None)
        rules.resolve_appeal(ap["id"], "staff:admin", True, "误判", "revoke")
        self.assertEqual(rules.get_case(orig["id"])["status"], "revoked")
        self.assertEqual(rules.get_case(ap["id"])["status"], "revoked")
        self.assertFalse(cm.get_content(orig["target_id"])["hidden"])


class QA(unittest.TestCase):
    def test_sampling_judging_and_candidates(self):
        auto = new_case("spam", status="dismissed", decided_by="rules", verdict={"decision": "no_violation"})
        staff = new_case("fraud", status="executed", decided_by="staff:reviewer", verdict={"decision": "no_violation"})
        res = reviewops.sample("staff:qa", 30, 50, seed=1)
        self.assertGreater(res["n"], 0)
        rows = {r["case_id"]: r for r in reviewops.qa_listing("open")}
        self.assertIn(auto["id"], rows)
        self.assertIn(staff["id"], rows)
        self.assertIn(rows[staff["id"]]["reason"], ("high_risk", "disagreement", "random"))
        with self.assertRaises(PermissionError):
            reviewops.judge(rows[staff["id"]]["id"], "staff:reviewer", True)
        with self.assertRaises(ValueError):
            reviewops.judge(rows[auto["id"]]["id"], "staff:qa", False, "", "")
        s = reviewops.judge(rows[auto["id"]]["id"], "staff:qa", False, "应判违规", "rule")
        k = db.one("SELECT * FROM correction_candidates WHERE id=?", (s["candidate_id"],))
        self.assertEqual((k["source"], k["target"]), ("qa", "rule"))
        reviewops.judge(rows[staff["id"]]["id"], "staff:qa", True)
        self.assertIsNotNone(reviewops.qa_stats()["pass_rate"])
        with self.assertRaises(ValueError):
            reviewops.promote(k["id"], "staff:admin", "model", "x", {}, can_of("admin"))
        with self.assertRaises(PermissionError):
            reviewops.promote(k["id"], "staff:qa", "penalty_matrix", "R-SPAM", {"ladder": ["warn"]}, can_of("qa"))
        out = reviewops.promote(k["id"], "staff:admin", "penalty_matrix", "R-SPAM", {"ladder": ["warn", "remove_content"]}, can_of("admin"))
        self.assertEqual(out["object"]["status"], "draft", "候选只能变成草稿，不能直接上线")
        with self.assertRaises(ValueError):
            reviewops.close_candidate(k["id"], "staff:admin", "accepted")
        self.assertEqual(reviewops.close_candidate(k["id"], "staff:admin", "rejected", "不采纳")["status"], "rejected")


class Metrics(unittest.TestCase):
    def test_compute_formulas(self):
        def r(pred, label, high=False, by="staff:x", st="executed", appeal=None):
            return {"pred": pred, "label": label, "high_risk": high, "decided_by": by, "status": st, "closed": True, "appeal": appeal,
                    "llm_called": True, "hours": 1.0, "handling_min": 5.0}
        rs = [r("violation", "violation"), r("violation", "violation", True), r("violation", "no_violation"),
              r("no_violation", "violation", True), r("no_violation", "no_violation", by="rules", st="dismissed"),
              r(None, None, by="rules", st="dismissed")]
        m = kpi.compute(rs)
        self.assertEqual((m["precision"], m["recall"], m["fpr"], m["high_risk_miss"]), (0.6667, 0.6667, 0.5, 0.5))
        self.assertEqual(m["labeled_n"], 5)
        e = kpi.compute([])
        self.assertTrue(all(e[k] is None for k in ("precision", "recall", "fpr", "human_rate", "p95_hours")), "没有数据不出数")


def make_dataset(prefix, scene, accused_prefix, n=60):
    bad, ok = ["加微信领红包", "兼职刷单日结", "私聊低价出号"], ["今天天气不错", "这张照片构图很好", "谢谢分享经验"]
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for i in range(n):
            base = (bad if i % 2 == 0 else ok)[i % 3]
            fh.write(json.dumps({"external_id": f"{prefix}-{i}", "reported_at": f"2026-0{3 + i * 5 // n}-{1 + i % 27:02d} 10:00",
                                 "reporter": f"rep{i % 5}", "accused": f"{accused_prefix}{i % 9}", "target_type": "comment",
                                 "target_text": f"{base}，{prefix}样本{i}号{'甲乙丙丁戊己庚辛'[i % 8] * (i % 4 + 1)}", "scene": scene},
                                ensure_ascii=False) + "\n")
    ingest.run(ingest.FileConnector(path, "synthetic", f"b7-{prefix}"), "test")
    for r in db.q("SELECT id,text FROM ingest_records WHERE status='valid' AND source=?", (f"b7-{prefix}",)):
        truth = "violation" if any(b in r["text"] for b in bad) else "no_violation"
        sample_labels.add(r["id"], truth, "staff:l1")
        sample_labels.add(r["id"], truth, "staff:l2")
    d = datasets.create(f"b7-{prefix}", "synthetic", "test", scenes=[scene])
    return d["id"]


class GoldenAndExperiments(unittest.TestCase):
    def test_golden_never_trains_and_leakage(self):
        train = make_dataset("train", "spam", "acc_t")
        gold = make_dataset("gold", "rumor", "acc_g")
        with self.assertRaises(ValueError):
            experiments.mark_golden(gold, "staff:model_manager")   # 草稿不能设黄金集
        datasets.freeze(train, "test")
        datasets.freeze(gold, "test")
        experiments.mark_golden(gold, "staff:model_manager")
        self.assertTrue(experiments.is_golden(gold))
        with self.assertRaises(ValueError):
            training.submit("majority", gold, "staff:model_manager")
        with self.assertRaises(ValueError):
            evaluation.evaluate(gold, "majority", "staff:model_manager")
        leak = experiments.leakage(train, gold)
        self.assertTrue(leak["ok"], leak)
        e = evaluation.evaluate(train, "majority", "staff:model_manager", golden_id=gold)
        self.assertIn("golden", e["metrics"])
        self.assertTrue(e["gates"]["checks"]["golden_no_leak"])
        # 同一批样本再建一个版本 → 与训练集完全重叠，泄漏检查不通过
        again = datasets.create("b7-train", "synthetic", "test", scenes=["spam"])["id"]
        datasets.freeze(again, "test")
        experiments.mark_golden(again, "test")
        self.assertFalse(experiments.leakage(train, again)["ok"])

    def test_experiment_modes_approval_and_release_gate(self):
        o = publish("penalty_matrix", "R-PORN", {"ladder": ["warn", "remove_content", "mute_7d"]}, to="canary",
                    creator="staff:admin", role="admin")
        with self.assertRaises(ValueError):
            experiments.run(o["id"], "replay", "staff:rule_manager")        # 没有离线评测
        draft = lifecycle.create("penalty_matrix", "R-PORN", {"ladder": ["warn", "mute_1d"]}, "staff:admin")
        with self.assertRaises(ValueError):
            experiments.run(draft["id"], "canary", "staff:rule_manager")    # 草稿不能做实验
        for _ in range(4):
            new_case("porn", status="dismissed", decided_by="staff:reviewer", verdict={"decision": "no_violation"})
        e = experiments.run(o["id"], "canary", "staff:rule_manager")
        self.assertIn("treatment", e["result"])
        self.assertEqual(e["result"]["treatment"]["n"] + e["result"]["control"]["n"],
                         len(kpi.rows(start=e["result"]["since"])))
        self.assertFalse(e["result"]["enough_labels"], "样本不足时不下结论")
        self.assertTrue(e["frozen_ok"])
        with self.assertRaises(PermissionError):
            experiments.approve(e["id"], "staff:rule_manager", can_of("rule_manager"))
        with self.assertRaises(PermissionError):
            experiments.approve(e["id"], "staff:admin", can_of("rule_manager"))
        cfg = rules.load_cfg()
        cfg["release_requires_experiment"] = True
        rules.save_cfg(cfg)
        try:
            with self.assertRaises(ValueError):
                lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
            experiments.approve(e["id"], "staff:governance_lead", can_of("governance_lead"))
            self.assertFalse(experiments.get(e["id"])["result"]["passed"])
            with self.assertRaises(ValueError, msg="只审批、实验不达标不能发布（Aris 2026-12-06 决策 6）"):
                lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
            self.assertFalse(lifecycle.get(o["id"])["checks"]["release_checks"][6]["ok"])
        finally:
            cfg = rules.load_cfg()
            cfg["release_requires_experiment"] = False
            rules.save_cfg(cfg)
        lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        p = experiments.run(o["id"], "production", "staff:rule_manager", days=7)
        self.assertIn("before", p["result"])
        self.assertFalse(p["result"]["passed"], "生产观察不作为发布证据")
        lifecycle.pause("penalty_matrix", "R-PORN", True, "staff:governance_lead", "测试收尾")


class Cockpit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_views_drill_trend_and_alerts(self):
        for _ in range(12):
            new_case("b7surge", status="received")
        db.x("INSERT INTO training_jobs(algo,status,created_by,created_at) VALUES('majority','failed','test',?)", (db.now(),))
        ov = cockpit.overview(30)
        self.assertEqual({"risk", "governance", "ai", "human", "cost", "alerts", "dictionary"} - set(ov), set())
        self.assertGreaterEqual(ov["risk"]["by_scenario"].get("b7surge", 0), 12)
        keys = {a["key"] for a in cockpit.alerts()}
        self.assertIn("report_surge", keys)
        self.assertIn("risk_spike:b7surge", keys)
        self.assertIn("task_failure", keys)
        self.assertNotIn("fpr", keys, "没有足够人工结论时不出比率告警")
        self.assertIn("delta", cockpit.trend(7))
        with self.assertRaises(ValueError):
            cockpit.drill("nope")
        self.assertIsInstance(cockpit.drill("human"), list)
        self.assertEqual(self.client.get("/admin/api/cockpit", headers=headers("reviewer")).status_code, 403)
        self.assertEqual(self.client.get("/admin/api/cockpit", headers=headers("auditor")).status_code, 200)


class ScopesAndDR(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_data_scope(self):
        a, b = new_case("spam"), new_case("fraud")
        assign(self.client, a["id"], "reviewer3")
        assign(self.client, b["id"], "reviewer3")
        self.assertEqual(self.client.put("/admin/api/scopes/reviewer3", headers=headers("reviewer3"),
                                         json={"spec": {"scenarios": ["spam"]}}).status_code, 403)
        self.client.put("/admin/api/scopes/reviewer3", headers=headers("admin"), json={"spec": {"scenarios": ["spam"]}}).raise_for_status()
        try:
            self.assertEqual(self.client.get(f"/admin/api/cases/{b['id']}", headers=headers("reviewer3")).status_code, 404)
            self.assertEqual(self.client.get(f"/admin/api/cases/{a['id']}", headers=headers("reviewer3")).status_code, 200)
            ids = {c["id"] for c in self.client.get("/admin/api/cases", headers=headers("reviewer3")).json()["cases"]}
            self.assertIn(a["id"], ids)
            self.assertNotIn(b["id"], ids)
        finally:
            staff_access.set_scope("reviewer3", None, "staff:admin")
        staff_access.set_scope("rule_manager", {"environments": ["production"]}, "staff:admin")
        try:
            r = self.client.post("/admin/api/strategy-experiments", headers=headers("rule_manager"), json={"object_id": 1, "mode": "replay"})
            self.assertEqual(r.status_code, 403)
            self.assertIn("数据范围", r.text)
            self.assertEqual(self.client.get("/admin/api/strategy-experiments", headers=headers("rule_manager")).status_code, 200)
        finally:
            staff_access.set_scope("rule_manager", None, "staff:admin")
        from app.admin_v3 import can_fn
        gl = {"name": "governance_lead", "role": "governance_lead"}
        self.assertTrue(can_fn(gl)("release.production"))
        staff_access.set_scope("governance_lead", {"production_release": False}, "staff:admin")
        try:
            self.assertFalse(can_fn(gl)("release.production"))
            self.assertTrue(can_fn(gl)("release.approve"))
        finally:
            staff_access.set_scope("governance_lead", None, "staff:admin")
        with self.assertRaises(ValueError):
            staff_access.set_scope("reviewer", {"environments": ["moon"]}, "staff:admin")

    def test_backup_verify_drill(self):
        rules.save_cfg(rules.load_cfg())
        m = dr.backup_all("staff:ops")
        self.assertIn("complaint.db", m["files"])
        self.assertIn("config/rules.json", m["files"])
        self.assertTrue(any(f.startswith("knowledge/") for f in m["files"]))
        self.assertFalse(any(os.path.basename(f) in dr.SECRETS for f in m["files"]), "密钥不进备份")
        self.assertTrue(dr.verify(m["name"])["ok"])
        d = dr.drill(m["name"], "staff:ops")
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["integrity"], "ok")
        st = dr.status()
        self.assertIsNotNone(st["measured"]["rpo_hours"])
        self.assertEqual((st["targets"]["rpo_hours"], st["targets"]["rto_minutes"]), (1, 120), "Aris 2026-12-06 决策 4")
        self.assertTrue(st["meets"]["rpo"] and st["meets"]["rto"])
        self.assertFalse(st["compliant"], "定时备份和异地备份没配置时不能显示达标")
        (dr.ROOT / m["name"] / "config" / "rules.json").write_text("{}", encoding="utf-8")
        self.assertFalse(dr.verify(m["name"])["ok"])
        self.assertFalse(dr.drill(m["name"], "staff:ops")["ok"])
        with self.assertRaises(ValueError):
            dr.verify("../../etc")
        self.assertEqual(self.client.post("/admin/api/dr/backup", headers=headers("auditor")).status_code, 403)

    def test_switches_unchanged(self):
        cfg = rules.load_cfg()
        self.assertFalse(cfg.get("auto_punish_authorized"))
        self.assertEqual(cfg.get("mode"), "human_confirm_all")
        self.assertEqual(cfg.get("auto_enabled_scenes"), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
