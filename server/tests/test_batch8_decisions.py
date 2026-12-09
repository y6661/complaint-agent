"""Aris 2026-12-06 七项产品决策：八项发布校验、F 场景禁止编造、工作流影子运行、容灾目标与备份、
审核 SLA 五档 + 强制双人盲审、生产发布实验门禁、企业微信告警适配器。

全部用合成数据（模拟数据测试，不是真实业务验证），不调用大模型，不访问网络（外发告警用假的发送函数），
不改变自动处罚开关。实验门禁保持默认开启。
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch8"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "rule_manager", "ops", "auditor", "governance_lead")) + \
    ",reviewer2:reviewer:test-password-reviewer2,reviewer3:reviewer:test-password-reviewer3,admin2:admin:test-password-admin2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["SCHEDULER_ENABLED"] = "0"
for k in ("ALERT_WECOM_WEBHOOK", "DR_BACKUP_KEY"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import alerting, db, dr, evidence, experiments, lifecycle, main, opsconfig, rbac, releasegate, reviewops, rules  # noqa: E402
from app import scheduler, staff_access  # noqa: E402

N = [0]


def headers(name):
    return {"X-Admin-Token": "test-admin-batch8" if name == "admin" else "test-password-" + name}


def can_of(role):
    return lambda p: rbac.can(role, p) or staff_access.has_grant(role, p)


def to_canary(kind, key, spec, percent=10, creator="staff:rule_manager", role="rule_manager"):
    o = lifecycle.create(kind, key, spec, creator, "测试")
    for st in ("testing", "review", "shadow", "canary"):
        approver = st in ("shadow", "canary")
        lifecycle.transition(o["id"], st, "staff:governance_lead" if approver else creator,
                             can_of("governance_lead" if approver else role), "测试", canary_percent=percent)
    return lifecycle.get(o["id"])


def new_case(scenario="spam", status="pending_review", **fields):
    N[0] += 1
    pid = f"P98{N[0]:04d}"
    db.x("INSERT INTO c_posts(id,author,content,created_at) VALUES(?,?,?,?)", (pid, f"b8_author{N[0]}", "测试内容", db.now()))
    c = rules.create_case("lu_xiaolu", None, pid, "测试举报", None, scenario)
    rules.update_case(c["id"], status=status, final_rule=fields.pop("final_rule", "R-SPAM"),
                      final_penalty=fields.pop("final_penalty", "remove_content"), **fields)
    return rules.get_case(c["id"])


def ago(minutes):
    return (dt.datetime.now() - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def assign(client, cid, name):
    client.put(f"/admin/api/assignments/case/{cid}", headers=headers("admin"), json={"name": name}).raise_for_status()


class D1ReleaseChecks(unittest.TestCase):
    def test_eight_checks_recorded_and_all_must_pass(self):
        self.assertEqual(list(releasegate.NAMES), ["structure", "interface", "variables", "permission", "security",
                                                   "dependencies", "experiment", "release_rollback"])
        o = to_canary("penalty_matrix", "R-PORN", {"ladder": ["warn", "remove_content", "mute_7d"]})
        with self.assertRaises(ValueError):
            lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        res = lifecycle.get(o["id"])["checks"]["release_checks"]
        self.assertEqual([r["key"] for r in res], list(releasegate.NAMES))
        by = {r["key"]: r for r in res}
        self.assertFalse(by["experiment"]["ok"], "没有实验 → 实验与测试校验不通过")
        for k in ("structure", "interface", "variables", "permission", "security", "dependencies", "release_rollback"):
            self.assertTrue(by[k]["ok"], by[k])
        base = dict(o, _actor="staff:governance_lead", _can_production=True, _from="canary")
        # 权限：创建者自己发布、或没有生产发布权
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, _actor=o["created_by"]))}["permission"]["ok"])
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, _can_production=False))}["permission"]["ok"])
        # 安全：规格里不能改全局开关、不能带密钥
        bad = releasegate.evaluate(dict(base, spec={**o["spec"], "note": {"webhook": "x"}}))
        self.assertFalse({r["key"]: r for r in bad}["security"]["ok"])
        bad = releasegate.evaluate(dict(base, spec={**o["spec"], "auto_punish_authorized": True}))
        self.assertFalse({r["key"]: r for r in bad}["security"]["ok"])
        # 结构
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, spec={"ladder": ["nope"]}))}["structure"]["ok"])
        # 变量：非工作流对象不允许 $ 引用
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, spec={**o["spec"], "note": "$input.x"}))}["variables"]["ok"])
        # 版本依赖：创建时记录的依赖版本变了
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, deps={"penalty_matrix:R-SPAM": 7}))}["dependencies"]["ok"])
        # 发布与回滚：只能从灰度发布
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(dict(base, _from="shadow"))}["release_rollback"]["ok"])
        # 接口：工作流引用未登记能力
        wf = dict(base, kind="workflow", spec={"nodes": [{"id": "a", "capability": "no_such_cap", "input": {"x": "$input.text"}}]})
        self.assertFalse({r["key"]: r for r in releasegate.evaluate(wf)}["interface"]["ok"])

    def test_draft_testing_shadow_not_blocked(self):
        o = lifecycle.create("penalty_matrix", "R-FRAUD", {"ladder": ["warn", "mute_7d"]}, "staff:rule_manager")
        for st in ("testing", "review", "shadow"):
            approver = st == "shadow"
            lifecycle.transition(o["id"], st, "staff:governance_lead" if approver else "staff:rule_manager",
                                 can_of("governance_lead" if approver else "rule_manager"), "测试")
        self.assertEqual(lifecycle.get(o["id"])["status"], "shadow", "草稿、测试、影子不受生产门禁阻塞")


class D6ExperimentGate(unittest.TestCase):
    def test_gate_default_on_and_protected(self):
        self.assertTrue(rules.load_cfg()["release_requires_experiment"])
        self.assertTrue(releasegate.experiment_required())

    def test_approved_but_not_passed_blocks_then_passing_experiment_releases(self):
        o = to_canary("penalty_matrix", "R-RUMOR", {"ladder": ["warn", "remove_content"]}, percent=50)
        # 只有少量样本的灰度对照：不达标
        e1 = experiments.run(o["id"], "canary", "staff:rule_manager")
        self.assertFalse(e1["result"]["passed"])
        self.assertTrue(e1["result"]["gate_failures"])
        experiments.approve(e1["id"], "staff:governance_lead", can_of("governance_lead"))
        with self.assertRaises(ValueError, msg="仅审批通过但实验不达标不能发布"):
            lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        # 足够多、人工结论一致的样本（合成）：两组都 ≥ 30 条有人工结论
        for _ in range(140):
            new_case("rumor", status="executed", decided_by="staff:reviewer", verdict={"decision": "violation"})
        e2 = experiments.run(o["id"], "canary", "staff:rule_manager")
        self.assertTrue(e2["result"]["passed"], e2["result"]["gate_failures"])
        with self.assertRaises(ValueError, msg="达标但没审批也不能发布"):
            lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        with self.assertRaises(PermissionError):
            experiments.approve(e2["id"], "staff:rule_manager", can_of("rule_manager"))
        experiments.approve(e2["id"], "staff:governance_lead", can_of("governance_lead"))
        lifecycle.transition(o["id"], "production", "staff:governance_lead", can_of("governance_lead"))
        self.assertEqual(lifecycle.get(o["id"])["status"], "production")
        self.assertTrue(all(r["ok"] for r in lifecycle.get(o["id"])["checks"]["release_checks"]))
        # 安全暂停、紧急回滚不被门禁阻塞，但变更日志里有豁免记录
        lifecycle.pause("penalty_matrix", "R-RUMOR", True, "staff:governance_lead", "安全暂停")
        lifecycle.pause("penalty_matrix", "R-RUMOR", False, "staff:governance_lead", "恢复")
        log = [c for c in lifecycle.changes("penalty_matrix", "R-RUMOR") if c["action"] in ("pause", "resume")]
        self.assertTrue(log and all("release_gate" in json.dumps(c, ensure_ascii=False) for c in log))

    def test_same_hash_required(self):
        o = to_canary("penalty_matrix", "R-COPYRIGHT", {"ladder": ["warn", "remove_content"]})
        e = experiments.run(o["id"], "canary", "staff:rule_manager")
        db.x("UPDATE strategy_experiments SET spec_sha='other', status='approved', result=? WHERE id=?",
             (json.dumps({**e["result"], "passed": True}), e["id"]))
        ev = experiments.release_evidence(lifecycle.get(o["id"]))
        self.assertEqual(ev["approved_passed"], [], "哈希不一致的实验不算")

    def test_shadow_and_production_observation_never_count(self):
        self.assertFalse(experiments._judge("shadow", {})[0])
        self.assertFalse(experiments._judge("production", {})[0])


class D2Scenes(unittest.TestCase):
    def test_no_invented_scenarios_and_generic_fallback(self):
        with self.assertRaises(ValueError):
            evidence.validate_scene({"name": "运营自定义", "scenarios": ["made_up_scene"]}, "F07")
        with self.assertRaises(ValueError):
            evidence.validate_scene({"name": "x", "scenarios": ["spam"]}, "F100")
        evidence.validate_scene({"name": "运营自定义：广告引流", "scenarios": ["spam"], "choices": {}}, "F42")
        self.assertIsNone(evidence.scene_for("harassment"), "没有生产场景配置时走通用策略兜底")
        with self.assertRaises(ValueError, msg="高危 / 冲突去向不能放宽（全局安全约束）"):
            evidence.validate_scene({"name": "x", "scenarios": ["spam"], "choices": {"P1": "auto_dismiss"}}, "F43")


class D3WorkflowShadow(unittest.TestCase):
    def test_switches_and_shadow_trigger(self):
        import inspect
        from app import workflow
        cfg = rules.load_cfg()
        self.assertEqual(cfg["mode"], "human_confirm_all")
        self.assertFalse(cfg.get("auto_punish_authorized"))
        self.assertEqual(cfg.get("auto_enabled_scenes"), {})
        self.assertTrue(cfg["fusion"]["shadow_signals"])
        self.assertIn('"system:trigger", "shadow"', inspect.getsource(workflow.on_report), "自动触发只用影子模式")


class D4DisasterRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_targets_defaults_and_admin_adjust(self):
        st = dr.status()
        self.assertEqual((st["targets"]["rpo_hours"], st["targets"]["rto_minutes"]), (1, 120))
        self.assertEqual(st["schedule"]["status"], "未启用")
        self.assertFalse(st["compliant"], "没有定时任务 / 异地备份时如实显示未达标")
        self.assertTrue(st["gaps"])
        r = self.client.put("/admin/api/ops/settings/dr_targets", headers=headers("ops"), json={"value": {"rpo_hours": 2}})
        self.assertEqual(r.status_code, 403, "只有管理员能调整")
        r = self.client.put("/admin/api/ops/settings/dr_targets", headers=headers("admin"), json={"value": {"rpo_hours": 2, "rto_minutes": 90}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(dr.status()["targets"]["rto_minutes"], 90)
        self.assertTrue(db.one("SELECT 1 FROM audit WHERE action='修改运维参数' AND detail LIKE '%dr_targets%'"))
        self.assertEqual(self.client.put("/admin/api/ops/settings/dr_targets", headers=headers("admin"),
                                         json={"value": {"rpo_hours": -1}}).status_code, 400)
        opsconfig.put("dr_targets", {"rpo_hours": 1, "rto_minutes": 120}, "staff:admin")
        g = self.client.get("/admin/api/ops/settings", headers=headers("auditor")).json()
        self.assertEqual(set(g["settings"]), set(opsconfig.DEFAULTS))

    def test_scheduled_backup_and_offsite(self):
        self.assertEqual([t for t in scheduler.tick() if t["task"] == "dr_backup"], [], "定时备份默认关闭")
        for b in dr.listing():  # 让已有备份「过期」，模拟距上次备份超过间隔
            mf = dr.ROOT / b["name"] / "manifest.json"
            m = json.loads(mf.read_text(encoding="utf-8"))
            m["created_at"] = ago(90)
            mf.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        opsconfig.put("dr_schedule", {"enabled": True}, "staff:admin")
        try:
            runs = [t for t in scheduler.tick() if t["task"] == "dr_backup"]
            self.assertTrue(runs and runs[0]["ok"], runs)
            self.assertEqual([t for t in scheduler.tick() if t["task"] == "dr_backup"], [], "间隔没到不重复备份")
        finally:
            opsconfig.put("dr_schedule", {"enabled": False}, "staff:admin")
        name = dr.listing()[0]["name"]
        self.assertEqual(opsconfig.get("dr_schedule")["interval_minutes"], 30, "Aris：建议间隔 30 分钟，默认关闭")
        # 未启用 / 目录不合法 / 缺依赖或缺密钥：如实显示，拒绝写异地副本（绝不写明文）
        self.assertEqual(dr.offsite_state()["status"], "未启用")
        with self.assertRaises(ValueError):
            opsconfig.put("dr_offsite", {"enabled": True, "target_dir": "relative/dir"}, "staff:admin")
        with self.assertRaises(ValueError):
            opsconfig.put("dr_offsite", {"enabled": True, "target_dir": str(dr.ROOT)}, "staff:admin")
        with self.assertRaises(ValueError):
            opsconfig.put("dr_offsite", {"enabled": False, "key_env": "sk-123456"}, "staff:admin")
        target = tempfile.mkdtemp()
        opsconfig.put("dr_offsite", {"enabled": True, "target_dir": target, "key_env": "DR_BACKUP_KEY"}, "staff:admin")
        try:
            st = dr.offsite_state()
            self.assertFalse(st["ready"])
            self.assertTrue(st["status"].startswith(("不可用", "未配置")), st)
            with self.assertRaises(ValueError):
                dr.offsite_copy(name, "staff:ops")
            self.assertEqual(os.listdir(target), [], "不可用时不写任何文件")
            # 用可逆的假加密器验证打包 → 加密 → 解密核对 → 篡改检测流程（真实加密需要可选依赖 cryptography）
            orig = dr._cipher

            class Fake:
                def encrypt(self, b):
                    return bytes(x ^ 0x5A for x in b)

                def decrypt(self, b):
                    return bytes(x ^ 0x5A for x in b)
            dr._cipher = lambda env: Fake()
            try:
                c = dr.offsite_copy(name, "staff:ops")
                self.assertTrue(c["verified_decrypt"])
                self.assertTrue(dr.offsite_verify(name)["ok"])
                enc = Path(target) / f"{name}.zip.enc"
                self.assertNotIn(b"complaint.db", enc.read_bytes()[:4096], "异地副本不是明文")
                data = bytearray(enc.read_bytes())
                data[100] ^= 0xFF
                enc.write_bytes(bytes(data))
                self.assertFalse(dr.offsite_verify(name)["ok"], "篡改后完整性校验不通过")
                self.assertTrue(dr.status()["meets"]["offsite"])
            finally:
                dr._cipher = orig
        finally:
            opsconfig.put("dr_offsite", {"enabled": False, "target_dir": ""}, "staff:admin")
        d = dr.drill(name, "staff:ops")
        self.assertTrue(d["ok"], d)
        st = dr.status()
        self.assertTrue(st["meets"]["rpo"] and st["meets"]["rto"])
        self.assertFalse(st["compliant"], "定时备份关着时仍不显示达标")


    @unittest.skipUnless(__import__("importlib").util.find_spec("cryptography"), "没装可选依赖 cryptography")
    def test_real_encryption_verify_and_restore(self):
        """真实 Fernet 加密：写副本 → 解密核对 → 从异地副本恢复演练 → 篡改 / 换密钥都能检出。密钥是测试临时生成的。"""
        from cryptography.fernet import Fernet
        name = dr.backup_all("staff:ops")["name"]
        target = tempfile.mkdtemp()
        os.environ["DR_BACKUP_KEY"] = Fernet.generate_key().decode()
        opsconfig.put("dr_offsite", {"enabled": True, "target_dir": target, "key_env": "DR_BACKUP_KEY"}, "staff:admin")
        try:
            self.assertTrue(dr.offsite_state()["ready"], dr.offsite_state())
            c = dr.offsite_copy(name, "staff:ops")
            self.assertTrue(c["verified_decrypt"])
            enc = Path(target) / f"{name}.zip.enc"
            self.assertTrue(enc.read_bytes().startswith(b"gAAAA"), "Fernet 密文")
            self.assertTrue(dr.offsite_verify(name)["ok"])
            d = dr.offsite_drill(name, "staff:ops")
            self.assertTrue(d["ok"], d)
            self.assertTrue(d["files_ok"] and d["integrity"] == "ok" and d["row_counts_ok"])
            r = self.client.post(f"/admin/api/dr/{name}/offsite/drill", headers=headers("ops"))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["ok"])
            # 换了密钥：解密失败，演练不通过
            os.environ["DR_BACKUP_KEY"] = Fernet.generate_key().decode()
            self.assertFalse(dr.offsite_verify(name)["ok"])
            self.assertFalse(dr.offsite_drill(name, "staff:ops")["ok"])
            # 任意口令也可以作为密钥（派生），篡改密文后检出
            os.environ["DR_BACKUP_KEY"] = "a long test passphrase only for this test"
            dr.offsite_copy(name, "staff:ops")
            data = bytearray(enc.read_bytes())
            data[len(data) // 2] ^= 0x01
            enc.write_bytes(bytes(data))
            self.assertFalse(dr.offsite_verify(name)["ok"])
            bad = dr.offsite_drill(name, "staff:ops")
            self.assertFalse(bad["ok"])
            self.assertFalse(bad["decrypt_ok"])
        finally:
            os.environ.pop("DR_BACKUP_KEY", None)
            opsconfig.put("dr_offsite", {"enabled": False, "target_dir": ""}, "staff:admin")


class D5ReviewSLA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def test_five_tiers_response_and_handle(self):
        sla = opsconfig.get("review_sla")
        self.assertEqual({k: (sla[k]["response"], sla[k]["handle"]) for k in opsconfig.SLA_TIERS},
                         {"urgent_high": (15, 120), "high": (30, 240), "normal": (240, 1440), "low": (1440, 4320), "appeal": (240, 2880)})
        urgent = new_case("threat")
        high = new_case("fraud")
        normal = new_case("spam")
        low = new_case("spam", priority=2)
        for c in (urgent, high, normal, low):
            db.x("UPDATE cases SET created_at=? WHERE id=?", (ago(20), c["id"]))
        q = {x["id"]: x for x in reviewops.queue()}
        self.assertEqual([q[c["id"]]["risk"] for c in (urgent, high, normal, low)], ["urgent_high", "high", "normal", "low"])
        self.assertTrue(q[urgent["id"]]["response_overdue"], "紧急高危 15 分钟没人响应")
        self.assertTrue(q[urgent["id"]]["escalate"])
        self.assertFalse(q[high["id"]]["response_overdue"], "一般高危 30 分钟内")
        self.assertFalse(q[normal["id"]]["overdue"])
        self.assertGreater(q[urgent["id"]]["score"], q[high["id"]]["score"])
        # 有审核员留下操作记录 = 已响应
        rules.audit(high["id"], "staff:reviewer", "查看证据", {})
        db.x("UPDATE cases SET created_at=? WHERE id=?", (ago(250), high["id"]))
        x = {i["id"]: i for i in reviewops.queue()}[high["id"]]
        self.assertFalse(x["response_overdue"])
        self.assertTrue(x["handle_overdue"], "一般高危 4 小时没处理完")
        # 超时只升级（审计 + 告警），不处罚、不改状态，每阶段只记一次
        before = {c["id"]: rules.get_case(c["id"])["status"] for c in (urgent, high)}
        done = reviewops.sla_sweep()
        self.assertTrue({urgent["id"], high["id"]} <= {d["case_id"] for d in done})
        self.assertEqual([d for d in reviewops.sla_sweep() if d["case_id"] in before], [], "同一阶段不重复升级")
        self.assertEqual({c: rules.get_case(c)["status"] for c in before}, before, "超时不改变案件状态")
        self.assertFalse(db.one("SELECT 1 FROM executions WHERE case_id IN (?,?)", tuple(before)))
        from app import cockpit
        self.assertTrue(any(a["key"] == "backlog" and a["level"] == "critical" for a in cockpit.alerts()))
        for c in (urgent, high, normal, low):
            rules.update_case(c["id"], status="closed_insufficient")

    def test_sla_settings_configurable_and_validated(self):
        with self.assertRaises(ValueError):
            opsconfig.put("review_sla", {"normal": {"response": 300, "handle": 200}}, "staff:admin")
        with self.assertRaises(ValueError):
            opsconfig.put("review_sla", {"urgent_scenarios": ["invented"]}, "staff:admin")
        opsconfig.put("review_sla", {"normal": {"response": 60}}, "staff:admin")
        self.assertEqual(opsconfig.get("review_sla")["normal"], {"response": 60, "handle": 1440})
        opsconfig.put("review_sla", {"normal": {"response": 240}}, "staff:admin")
        with self.assertRaises(ValueError, msg="双审底线不能用策略关闭"):
            reviewops.validate_policy({"double_review": {"heavy": False}})
        with self.assertRaises(ValueError):
            reviewops.validate_policy({"sla_hours": {"high": 1}})

    def test_forced_double_review_heavy_and_arbitration(self):
        c = new_case("spam", final_penalty="ban")
        self.assertIn("heavy", reviewops.forced(c))
        assign(self.client, c["id"], "reviewer")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin"), json={"reason": "初审"})
        self.assertEqual(r.json()["pending"]["stage"], "need_second")
        self.assertEqual(rules.get_case(c["id"])["status"], "pending_review")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin"), json={})
        self.assertEqual(r.status_code, 403, "同一人不能投两次")
        v = self.client.get(f"/admin/api/review/cases/{c['id']}/votes", headers=headers("reviewer")).json()
        self.assertTrue(v["blind"] and v["votes"] == [], "盲审")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin2"),
                             json={"penalty": "mute_7d", "reason": "情节较轻"})
        self.assertEqual(r.json()["pending"]["stage"], "need_arbitration", "意见不一致进入第三人仲裁")
        assign(self.client, c["id"], "reviewer3")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("reviewer3"), json={"penalty": "mute_7d", "reason": "仲裁"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(rules.get_case(c["id"])["status"], "executed")
        self.assertEqual([v["round"] for v in reviewops._votes(c["id"])], ["first", "second", "arbitration"])

    def test_heavy_review_requires_another_eligible_admin(self):
        from unittest.mock import patch

        c = new_case("spam", final_penalty="ban")
        with patch.object(main.config, "STAFF_TOKENS", "reviewer:reviewer:test-password-reviewer"):
            r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin"), json={})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("缺少另一位具备资格的管理员", r.json()["detail"])
        self.assertFalse(reviewops._votes(c["id"]))
        self.assertEqual(rules.get_case(c["id"])["status"], "pending_review")
        rules.update_case(c["id"], status="closed_insufficient")

    def test_heavy_requested_on_normal_case_and_long_mute(self):
        c = new_case("spam")
        self.assertEqual(reviewops.tier(c), "ai_assisted")
        self.assertEqual(reviewops.tier(c, penalty="mute_30d"), "double", "改判成长期禁言也要双审")
        r = self.client.post(f"/admin/api/cases/{c['id']}/approve", headers=headers("admin"), json={"penalty": "mute_30d"})
        self.assertIn("pending", r.json())
        # 第一票之后，任何人用轻处罚也不能单人直接定案
        assign(self.client, c["id"], "reviewer")
        r = self.client.post(f"/admin/api/cases/{c['id']}/dismiss", headers=headers("reviewer"), json={})
        self.assertEqual(r.json()["pending"]["stage"], "need_arbitration")
        rules.update_case(c["id"], status="closed_insufficient")

    def test_high_risk_and_evidence_conflict(self):
        c = new_case("privacy", final_penalty="warn")
        self.assertIn("high_risk", reviewops.forced(c))
        c2 = new_case("spam", final_penalty="warn")
        self.assertEqual(reviewops.forced(c2), [])
        evidence.record(c2["id"], "test", {"level": "L2", "principle": "P5", "outcome": "human_review", "signals": {},
                                          "conflicts": [{"type": "model_vs_rule"}]}, "human", "合成冲突")
        self.assertIn("evidence_conflict", reviewops.forced(c2))
        for x in (c, c2):
            rules.update_case(x["id"], status="closed_insufficient")

    def test_heavy_appeal_double_and_independence(self):
        orig = new_case("spam", final_penalty="ban")
        self.assertTrue(rules.execute(orig["id"], "R-SPAM", "ban", "staff:admin", "测试"))
        ap = rules.create_appeal(rules.get_case(orig["id"]), None, "我冤枉", None)
        self.assertEqual(reviewops.forced(rules.get_case(ap["id"])), ["heavy_appeal"])
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("admin"), json={"outcome": "uphold", "reason": "x"})
        self.assertEqual(r.status_code, 403, "申诉不得由原定案人员处理")
        assign(self.client, ap["id"], "reviewer")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer"), json={"outcome": "uphold", "reason": "维持"})
        self.assertEqual(r.json()["pending"]["stage"], "need_second", "重处罚申诉强制双审")
        self.assertEqual(rules.get_case(ap["id"])["status"], "pending_review")
        assign(self.client, ap["id"], "reviewer2")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer2"), json={"outcome": "uphold", "reason": "维持"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("pending", r.json())
        self.assertEqual(rules.get_case(ap["id"])["status"], "upheld")

    def test_light_appeal_stays_single(self):
        orig = new_case("spam", final_penalty="warn")
        self.assertTrue(rules.execute(orig["id"], "R-SPAM", "warn", "staff:reviewer", "测试"))
        ap = rules.create_appeal(rules.get_case(orig["id"]), None, "x", None)
        self.assertEqual(reviewops.tier(rules.get_case(ap["id"])), "independent_appeal")
        assign(self.client, ap["id"], "reviewer2")
        r = self.client.post(f"/admin/api/cases/{ap['id']}/appeal", headers=headers("reviewer2"), json={"outcome": "uphold", "reason": "维持"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rules.get_case(ap["id"])["status"], "upheld")


class D7Alerting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url="https://testserver")

    def setUp(self):
        db.x("DELETE FROM alert_state")
        db.x("DELETE FROM alert_outbox")
        self.sent = []

    def sender(self, url, text):
        self.sent.append((url, text))
        return "sent", ""

    A = {"key": "fpr", "name": "误杀率异常", "level": "warning", "message": "用户 13800001234 邮箱 a@b.com", "value": 3, "method": "z 检验"}

    def test_default_off_never_sends(self):
        ch = alerting.channel_status()
        self.assertFalse(ch["wecom"]["enabled"])
        self.assertEqual(ch["sms"]["status"], "预留，未接入")
        r = alerting.dispatch([self.A], sender=self.sender)
        self.assertEqual(self.sent, [], "默认不启用、不发送")
        self.assertEqual([d["status"] for d in r["deliveries"]], ["disabled"])
        with self.assertRaises(ValueError):
            opsconfig.put("alert_channels", {"sms": {"enabled": True}}, "staff:admin")
        with self.assertRaises(ValueError):
            opsconfig.put("alert_channels", {"wecom": {"webhook_env": "https://qyapi.weixin.qq.com/x?key=1"}}, "staff:admin")

    def test_enabled_without_webhook_is_not_configured(self):
        opsconfig.put("alert_channels", {"wecom": {"enabled": True}}, "staff:admin")
        try:
            r = alerting.dispatch([self.A], sender=self.sender)
            self.assertEqual([d["status"] for d in r["deliveries"]], ["not_configured"])
            self.assertEqual(self.sent, [])
        finally:
            opsconfig.put("alert_channels", {"wecom": {"enabled": False}}, "staff:admin")

    def test_levels_dedupe_upgrade_rate_limit_recovery_and_masking(self):
        os.environ["ALERT_WECOM_WEBHOOK"] = "https://example.invalid/webhook?key=fake"
        opsconfig.put("alert_channels", {"wecom": {"enabled": True, "min_level": "warning"}}, "staff:admin")
        opsconfig.put("alert_policy", {"dedupe_minutes": 60, "max_per_hour": 3, "recovery_notice": True}, "staff:admin")
        try:
            info = {**self.A, "key": "minor", "level": "info"}
            alerting.dispatch([self.A, info], sender=self.sender)
            self.assertEqual(len(self.sent), 1, "低于 min_level 的不发")
            text = self.sent[0][1]
            self.assertNotIn("13800001234", text)
            self.assertNotIn("a@b.com", text)
            self.assertIn("误杀率异常", text)
            alerting.dispatch([self.A, info], sender=self.sender)
            self.assertEqual(len(self.sent), 1, "去重窗口内不重复发")
            alerting.dispatch([{**self.A, "level": "critical"}, info], sender=self.sender)
            self.assertEqual(len(self.sent), 2, "级别升高立即再发")
            alerting.dispatch([info], sender=self.sender)
            self.assertEqual(len(self.sent), 3)
            self.assertIn("已恢复", self.sent[-1][1], "恢复通知")
            r = alerting.dispatch([{**self.A, "key": f"k{i}"} for i in range(3)], sender=self.sender)
            self.assertEqual(len(self.sent), 3, "每小时最多 3 条")
            self.assertTrue(all(d["status"] == "rate_limited" for d in r["deliveries"]))
            self.assertEqual(alerting.mask("https://x.com/a?key=secret 123456789"), "https://x.com/a?*** 12*****89")
        finally:
            os.environ.pop("ALERT_WECOM_WEBHOOK", None)
            opsconfig.put("alert_channels", {"wecom": {"enabled": False}}, "staff:admin")
            opsconfig.put("alert_policy", {"max_per_hour": 20}, "staff:admin")

    def test_recovery_retries_until_sent_and_stays_deduped(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"ALERT_WECOM_WEBHOOK": "https://example.invalid/webhook"}):
            opsconfig.put("alert_channels", {"wecom": {"enabled": True}}, "staff:admin")
            opsconfig.put("alert_policy", {"max_per_hour": 1, "recovery_notice": True}, "staff:admin")
            try:
                alerting.dispatch([self.A], sender=self.sender)
                limited = alerting.dispatch([], sender=self.sender)
                self.assertEqual([d["status"] for d in limited["deliveries"]], ["rate_limited"])
                self.assertEqual(len(self.sent), 1)
                opsconfig.put("alert_policy", {"max_per_hour": 20, "recovery_notice": True}, "staff:admin")
                failed = alerting.dispatch([], sender=lambda *_: ("failed", "fixture"))
                self.assertEqual([d["status"] for d in failed["deliveries"]], ["failed"])
                self.assertEqual(db.one("SELECT active,recovery_pending FROM alert_state WHERE key=?", (self.A["key"],)),
                                 {"active": 0, "recovery_pending": 1})
                recovered = alerting.dispatch([], sender=self.sender)
                self.assertEqual([d["status"] for d in recovered["deliveries"]], ["sent"])
                self.assertIn("已恢复", self.sent[-1][1])
                self.assertEqual(alerting.dispatch([], sender=self.sender)["deliveries"], [])
            finally:
                opsconfig.put("alert_channels", {"wecom": {"enabled": False}}, "staff:admin")
                opsconfig.put("alert_policy", {"max_per_hour": 20}, "staff:admin")

    def test_api_permissions_and_no_secret_echo(self):
        self.assertEqual(self.client.get("/admin/api/alerts/channels", headers=headers("reviewer")).status_code, 403)
        os.environ["ALERT_WECOM_WEBHOOK"] = "https://example.invalid/webhook?key=fake-secret"
        try:
            r = self.client.get("/admin/api/alerts/channels", headers=headers("ops"))
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("fake-secret", r.text, "Webhook 地址不回显")
            r = self.client.post("/admin/api/alerts/dispatch", headers=headers("ops"))
            self.assertEqual(r.status_code, 200)
            self.assertTrue(all(d["status"] == "disabled" for d in r.json()["deliveries"]), "通道没开启时不发")
        finally:
            os.environ.pop("ALERT_WECOM_WEBHOOK", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
