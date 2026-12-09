"""V2.1：通用身份认证（P1）、多平台租户隔离（P2）、标准化事件接入与回推（P3）。

全部用合成数据（模拟数据测试，不是真实业务验证），不调用大模型，不访问网络（回推用假的发送函数），
不改变自动处罚开关。重点验证：RAG / Agent 调查工具 / 知识库检索 / 风险资产 / 巡检 / 后台列表与导出不会跨平台泄露。
"""
import json
import os
import tempfile
import time
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-v21"
os.environ["STAFF_TOKENS"] = ",".join(f"{r}:{r}:test-password-{r}" for r in ("reviewer", "ops", "auditor", "governance_lead"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["SCHEDULER_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import (agent, assets, community as cm, db, events, events_api, features, investigator, investigator_tools, kb, labels, main,  # noqa: E402
                 outbox, platforms, rules, staff_access, vectors)

SAFETY = None


def H(name="admin"):
    return {"X-Admin-Token": "test-admin-v21" if name == "admin" else "test-password-" + name}


def setUpModule():
    global SAFETY
    cfg = rules.load_cfg()
    SAFETY = (cfg["mode"], cfg.get("auto_punish_authorized"), json.dumps(cfg.get("auto_enabled_scenes")))
    rules.process_async = lambda cid: None  # 不启动后台研判线程（测试里手动推进状态）


def tearDownModule():
    cfg = rules.load_cfg()
    assert (cfg["mode"], cfg.get("auto_punish_authorized"), json.dumps(cfg.get("auto_enabled_scenes"))) == SAFETY, "安全开关被改动"


class Base(unittest.TestCase):
    keys: dict = {}

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        for pid in ("acme", "beta"):
            if not platforms.get(pid):
                r = cls.client.post("/admin/api/platforms", headers=H(), json={"id": pid, "name": pid.upper()})
                assert r.status_code == 200, r.text
                Base.keys[pid] = r.json()["keys"]

    def signed(self, pid, method, path, body: dict | None = None, ts=None, secret=None):
        raw = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        ts = str(int(ts or time.time()))
        sig = events_api.sign(secret or platforms.secret(pid, "events"), ts, method, path, raw)
        hdr = {"X-CA-Platform": pid, "X-CA-Timestamp": ts, "X-CA-Signature": sig, "Content-Type": "application/json"}
        if method == "POST":
            return self.client.post(path, content=raw, headers=hdr)
        return self.client.get(path, headers=hdr)

    def event(self, pid, eid, typ, data):
        return self.signed(pid, "POST", "/v1/events", {"event_id": eid, "type": typ, "data": data})

    def decide(self, cid, status="executed"):
        """模拟人工定案（合成数据）：状态 + 人工决定者，供知识库入库 / 哈希库等测试。"""
        c = rules.get_case(cid)
        rules.update_case(cid, status=status, decided_by="staff:admin", final_rule="R-SPAM", final_penalty="remove_content",
                          content_hash=features.content_hash((rules._content_texts(c) or [""])[-1]), snapshot=rules.snapshot(c))
        return rules.get_case(cid)


class P1Identity(Base):
    def test_model_inference_limit_is_bounded(self):
        case_id = 123456
        db.x("INSERT INTO ml_inferences(case_id,model) VALUES(?,?)", (case_id, "fixture"))
        path = "/admin/api/models-inferences"
        for limit, expected in ((0, []), (1, [case_id]), (1000, [case_id])):
            with self.subTest(limit=limit):
                result = self.client.get(path, headers=H(), params={"case_id": case_id, "limit": limit})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual([row["case_id"] for row in result.json()], expected)
        for limit in (-1, 1001):
            self.assertEqual(self.client.get(path, headers=H(), params={"limit": limit}).status_code, 422)

    def test_case_filters_reject_unknown_values(self):
        path = "/admin/api/cases"
        for name in ("kind", "status"):
            self.assertEqual(self.client.get(path, headers=H(), params={name: "unknown"}).status_code, 400)
        result = self.client.get(path, headers=H(), params={"kind": "report", "status": "received"})
        self.assertEqual(result.status_code, 200, result.text)

    def test_keys_shown_once_and_admin_only(self):
        lst = self.client.get("/admin/api/platforms", headers=H("ops")).json()
        self.assertNotIn("keys", json.dumps(lst))
        self.assertNotIn(self.keys["acme"]["user_token_secret"], json.dumps(lst))
        self.assertEqual(self.client.post("/admin/api/platforms", headers=H("ops"), json={"id": "x1", "name": "x"}).status_code, 403)
        audit_rows = db.q("SELECT detail FROM audit WHERE action IN ('创建业务平台','轮换平台密钥')")
        self.assertTrue(audit_rows)
        self.assertFalse(any(self.keys["acme"]["events_secret"] in r["detail"] for r in audit_rows), "密钥不能进审计")
        self.assertEqual(self.client.post("/admin/api/platforms", headers=H(), json={"id": "Bad ID", "name": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/admin/api/platforms", headers=H(),
                                          json={"id": "cb1", "name": "x", "callback_url": "http://evil.example.com/cb"}).status_code, 400)

    def test_platform_token_login_and_rejections(self):
        tok = platforms.issue_user_token("acme", "u-100")
        r = self.client.post("/api/login", json={"platform_token": tok})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["platform"], "acme")
        session = r.json()["token"]
        self.assertEqual(self.client.get("/api/messages", headers={"Authorization": "Bearer " + session}).status_code, 200)
        self.assertEqual(db.one("SELECT forum_uid, platform_id FROM users WHERE id='p:acme:u-100'"),
                         {"forum_uid": "acme:u-100", "platform_id": "acme"})
        bad = [
            tok[:-2] + ("00" if not tok.endswith("00") else "11"),                          # 签名被改
            platforms.issue_user_token("acme", "u-100", now=int(time.time()) - 7200, ttl=3600),  # 过期
            platforms.issue_user_token("acme", "u-100", ttl=86400 * 2),                    # 有效期超过 24 小时
            platforms.issue_user_token("acme", "u-100", key=platforms.secret("beta", "user_token")),  # 用别的平台的密钥
            platforms.issue_user_token("acme", "u 100"),                                     # 非法用户编号
            platforms.issue_user_token("acme", "u-100", key=platforms.secret("acme", "events")),  # 用途混用
            "pt1.garbage.sig", "", "x" * 3000,
        ]
        for b in bad:
            self.assertEqual(self.client.post("/api/login", json={"platform_token": b}).status_code in (401, 400), True, b[:40])
        self.assertEqual(self.client.post("/api/login", json={"platform_token": bad[0]}).status_code, 401)

    def test_disable_and_rotate_invalidate(self):
        r = self.client.post("/admin/api/platforms", headers=H(), json={"id": "gamma", "name": "G"})
        self.assertEqual(r.status_code, 200)
        tok = platforms.issue_user_token("gamma", "g1")
        session = self.client.post("/api/login", json={"platform_token": tok}).json()["token"]
        auth = {"Authorization": "Bearer " + session}
        self.assertEqual(self.client.post("/admin/api/platforms/gamma/rotate", headers=H()).status_code, 200)
        self.assertEqual(self.client.post("/api/login", json={"platform_token": tok}).status_code, 401, "轮换后旧令牌失效")
        self.assertEqual(self.client.post("/admin/api/platforms/gamma", headers=H(), json={"status": "disabled"}).status_code, 200)
        self.assertEqual(self.client.get("/api/messages", headers=auth).status_code, 401, "停用平台后已登录会话失效")
        self.assertEqual(self.client.post("/admin/api/platforms/default", headers=H(), json={"status": "disabled"}).status_code, 400)

    def test_old_dev_login_unchanged(self):
        r = self.client.post("/api/login", json={"device_id": "devdevice123"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["dev_mode"])
        self.assertIn("dev", self.client.get("/api/login/methods").json()["methods"])
        self.assertIn("platform_token", self.client.get("/api/login/methods").json()["methods"])


class P2Isolation(Base):
    def test_asset_verification_uses_own_platform_and_public_conflicts(self):
        word = "仅乙平台样本观测词"
        for pid, text in (("acme", "正常业务回归样本"), ("beta", word)):
            cm.upsert_content(pid, "asset-verify-demo", "post", "fixture", text, "2050-01-01 00:00:00")
            case = rules.create_case("reporter", None, "asset-verify-demo", "测试", None,
                                     target_kind="content", platform=pid)
            rules.update_case(case["id"], status="dismissed", decided_by="staff:fixture")
        assets.add({"type": "word", "value": word, "list": "exempt", "platform_id": "beta", "approve": True}, "staff:admin")
        private = assets.add({"type": "word", "value": word, "list": "block", "platform_id": "acme"}, "staff:reviewer")
        db.x("UPDATE risk_assets SET verify=? WHERE id=?", ('{"ok":false,"posts_hit":1}', private["id"]))
        self.assertEqual(assets.get(private["id"])["verify"], {"needs_recheck": True})
        result = assets.verify(private["id"])
        self.assertEqual(assets.get(private["id"])["verify"], result)
        self.assertEqual(result["posts_hit"], 0)
        self.assertEqual(result["staff_cases"], {"violation": 0, "no_violation": 0})
        self.assertTrue(result["ok"])
        assets.add({"type": "word", "value": word, "list": "exempt", "approve": True}, "staff:admin")
        self.assertFalse(assets.verify(private["id"])["ok"])

    def test_asset_csv_uses_text_cells_and_round_trips(self):
        import csv
        import io

        value, evidence = "+样本短语", "  @站内记录"
        assets.add({"type": "word", "value": value, "evidence": evidence, "platform_id": "acme"}, "staff:reviewer")
        exported = assets.export("csv", "acme")
        row = next(r for r in csv.DictReader(io.StringIO(exported)) if r["value"] == "'" + value)
        self.assertEqual(row["evidence"], "'" + evidence)
        self.assertCountEqual(row["_escaped_text"].split("|"), ["value", "evidence"])
        self.assertTrue(any(r["value"] == value for r in json.loads(assets.export("json", "acme"))))
        self.assertFalse(assets.import_(exported, "csv", "staff:admin")["errors"])
        imported = db.one("SELECT value,evidence FROM risk_assets WHERE value=? AND platform_id=''", (value,))
        self.assertEqual(imported, {"value": value, "evidence": evidence})

    def test_same_external_ids_never_cross(self):
        dflt = db.one("SELECT id, author, content FROM c_posts WHERE platform_id='default' AND kind='post' LIMIT 1")
        # acme 推送一条与默认平台同号的内容
        r = self.event("acme", "e-same-1", "content.upsert", {"id": dflt["id"], "kind": "post", "author": dflt["author"],
                                                                "content": "ACME 自己的帖子内容"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(cm.get_content(dflt["id"])["content"], dflt["content"], "默认平台数据不能被覆盖")
        self.assertEqual(cm.get_content("acme:" + dflt["id"])["content"], "ACME 自己的帖子内容")
        self.assertEqual(cm.find_user(dflt["author"], "acme")["username"], "acme:" + dflt["author"])
        self.assertEqual(cm.find_user(dflt["author"])["username"], dflt["author"])
        # acme 举报这个编号 → 只会落在 acme 的那条
        r = self.event("acme", "e-same-2", "report.created", {"reporter": "rep1", "target": {"kind": "content", "id": dflt["id"]},
                                                                "reason": "测试"})
        c = rules.case_by_no(r.json()["case_no"])
        self.assertEqual((c["platform_id"], c["target_id"], c["accused"]), ("acme", "acme:" + dflt["id"], "acme:" + dflt["author"]))
        # 申诉 / 用户 ID 编号用别的平台前缀伪造 → 校验拒绝
        self.assertEqual(self.event("acme", "e-bad-id", "user.upsert", {"id": "beta:u1"}).status_code, 400)

    def _two_platform_cases(self, tag, text):
        out = {}
        for pid in ("acme", "beta"):
            self.event(pid, f"{tag}-c-{pid}", "content.upsert", {"id": f"{tag}1", "kind": "post", "author": f"{tag}author",
                                                                  "content": text})
            r = self.event(pid, f"{tag}-r-{pid}", "report.created", {"reporter": f"{tag}rep", "target": {"kind": "content", "id": f"{tag}1"},
                                                                       "reason": "引流广告"})
            out[pid] = rules.case_by_no(r.json()["case_no"])
        return out

    def test_rag_vectors_are_platform_scoped(self):
        secret_text = "阿克米独家私有暗号紫色长颈鹿加微信领取福利"
        cs = self._two_platform_cases("vec", secret_text)
        a = self.decide(cs["acme"]["id"])
        self.assertIn("violation", vectors.ingest_case(a["id"], "staff:admin"))
        row = db.one("SELECT platform_id FROM vec_items WHERE source_case=?", (a["id"],))
        self.assertEqual(row["platform_id"], "acme")
        hits_a = vectors.search(secret_text, ("violation",), 5, "bm25", platform="acme")
        hits_b = vectors.search(secret_text, ("violation",), 5, "bm25", platform="beta")
        self.assertTrue(any(h["source_case"] == a["id"] for h in hits_a))
        self.assertFalse(any(h["source_case"] == a["id"] for h in hits_b), "RAG 不能检索到其他平台的案例")
        self.assertFalse(vectors.signals(secret_text, platform="beta")["vec_top"], "决策检索信号不能用其他平台的案例")
        # 公共政策知识两个平台都能检到
        vectors.ingest_policy(main.config.KNOWLEDGE_DIR)
        pol = db.one("SELECT text FROM vec_items WHERE kb='policy' LIMIT 1")
        self.assertTrue(pol)
        if pol:
            self.assertTrue(vectors.search(pol["text"][:40], ("policy",), 3, "bm25", platform="beta"))
            self.assertEqual(db.one("SELECT platform_id FROM vec_items WHERE kb='policy' LIMIT 1")["platform_id"], "")
        with self.assertRaises(ValueError):  # 案例知识不能伪装成公共知识
            vectors.add("violation", "x 公共", data_source="imported", platform="")
        # 能力接口（工作流用）默认只看默认平台
        from app import capabilities
        self.assertFalse(any(r.get("ref") == f"case-{a['id']}" for r in capabilities.REGISTRY["kb.search"].fn(secret_text)))

    def test_kb_corrections_scoped(self):
        uid = "p:acme:faq-user"
        db.ensure_user(uid)
        sid = db.current_session(uid)["id"]
        mid = db.add_message(sid, "user", "积分怎么兑换", {})
        r = self.client.post("/admin/api/corrections", headers=H(), json={"question": "阿克米积分怎么兑换紫色长颈鹿",
                                                                           "answer": "阿克米专属答案", "message_id": mid})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.one("SELECT platform_id FROM corrections WHERE id=?", (r.json()["id"],))["platform_id"], "acme")
        hit = lambda p: any("阿克米专属答案" in c.text for _, c in kb.INDEX.search("阿克米积分兑换紫色长颈鹿", 5, platform=p))  # noqa: E731
        self.assertTrue(hit("acme"))
        self.assertFalse(hit("beta"))
        self.assertFalse(hit("default"))
        self.assertNotIn("阿克米专属答案", agent.run_tool("search_knowledge", {"query": "阿克米积分兑换紫色长颈鹿"}, "p:beta:x", 0, {}))
        self.assertIn("阿克米专属答案", agent.run_tool("search_knowledge", {"query": "阿克米积分兑换紫色长颈鹿"}, uid, 0, {}))
        # 研判 Agent 的规则检索只查公共规则，不带任何平台的纠错问答
        self.assertNotIn("阿克米专属答案", investigator_tools.run_tool("search_rules", {"query": "阿克米积分兑换紫色长颈鹿"}, None))

    def test_investigator_tools_cannot_reach_other_platform(self):
        cs = self._two_platform_cases("inv", "这是一条用于调查工具隔离测试的帖子内容，带有一些文字用来计算相似度")
        b = cs["beta"]
        scope = investigator_tools.Scope(b, rules.load_cfg())
        for tool, args in (("get_content", {"id": "acme:inv1"}), ("get_edit_history", {"id": "acme:inv1"}),
                           ("get_user_profile", {"username": "acme:invauthor"}), ("get_violation_history", {"username": "acme:invauthor"}),
                           ("get_user_contents", {"username": "acme:invauthor"}), ("find_similar_contents", {"id": "acme:inv1"}),
                           ("get_interactions", {"user_a": "acme:invauthor", "user_b": "beta:invrep"})):
            self.assertEqual(investigator_tools.run_tool(tool, args, scope), investigator_tools.DENIED, tool)
        own = investigator_tools.run_tool("find_similar_contents", {"id": "beta:inv1"}, scope)
        self.assertNotIn("acme:", own, "相似内容不能返回其他平台的内容")
        self.assertFalse([x for x in cm.similar_contents("beta:inv1") if not x["id"].startswith("beta:")])

    def test_assets_features_and_hash_library_scoped(self):
        cs = self._two_platform_cases("ast", "联系 13912345678 领福利 资产隔离测试")
        a = self.decide(cs["acme"]["id"])
        rules.update_case(a["id"], verdict={"evidence": [{"quote": "联系 13912345678 领福利"}]})
        rules.learn_identifiers(a["id"])
        learned = db.q("SELECT platform_id FROM risk_assets WHERE value='13912345678'")
        self.assertTrue(learned, "R-SPAM 定案应沉淀号码")
        if learned:
            self.assertEqual({r["platform_id"] for r in learned}, {"acme"})
            hr = next(h for h in rules.load_cfg()["hard_rules"] if h["id"] == "HR-KNOWN-SCAM")
            self.assertNotIn("13912345678", hr["exact"], "其他平台学到的号码不能写进共用规则")
        assets.add({"type": "phone", "value": "13800001111", "list": "block", "source": "manual", "approve": True,
                    "platform_id": "acme"}, "staff:admin")
        assets.add({"type": "word", "value": "公共违禁测试词", "list": "block", "source": "manual", "approve": True}, "staff:admin")
        self.assertTrue(assets.match("打 13800001111", platform="acme"))
        self.assertFalse(assets.match("打 13800001111", platform="beta"))
        self.assertFalse(assets.match("打 13800001111"))
        self.assertTrue(assets.match("含公共违禁测试词", platform="beta"))
        # 同一号码各平台可以各自登记，互不冲突
        assets.add({"type": "phone", "value": "13800001111", "list": "block", "source": "manual", "platform_id": "beta"}, "staff:admin")
        with self.assertRaises(ValueError):
            assets.add({"type": "phone", "value": "13800002222", "list": "block", "source": "staff_case"}, "staff:admin")
        # 已确认违规内容哈希库：acme 的定案不影响 beta 的同内容案件
        f_b = features.compute(rules.get_case(cs["beta"]["id"]), rules.load_cfg())
        self.assertEqual(f_b["confirmed_hash_hit"], "")
        self.assertEqual(rules.tenant_cfg(rules.load_cfg(), "beta")["hard_rules"][0].get("exact", []) if
                         rules.load_cfg()["hard_rules"][0]["id"] == "HR-KNOWN-SCAM" else [], [])
        known = next((h for h in rules.tenant_cfg(rules.load_cfg(), "beta")["hard_rules"] if h["id"] == "HR-KNOWN-SCAM"), {"exact": []})
        self.assertEqual(known["exact"], [], "默认平台学到的诈骗号码名单不用于其他平台")

    def test_patrol_and_events_scoped(self):
        spam = "加群领红包 巡检隔离测试 一模一样的批量内容 快来"
        for pid in ("acme", "beta"):
            self.event(pid, f"pat-{pid}", "content.upsert", {"id": "pat1", "kind": "post", "author": "patroller", "content": spam})
        events.patrol()
        clusters = [e for e in events.search(source="cluster") if "patroller" in e["subject_id"]]
        self.assertFalse(clusters, "不同平台的相同内容不能聚成一个跨平台簇")
        cs = self._two_platform_cases("evt", "事件关联隔离测试内容")
        e = events.add("passive", "manual", "content", "acme:evt1", {"d": 1}, "test")
        self.assertEqual(e["platform_id"], "acme")
        with self.assertRaises(ValueError):
            events.link(e["id"], cs["beta"]["id"], "test")
        events.link(e["id"], cs["acme"]["id"], "test")
        self.assertTrue(all(x["platform_id"] == "beta" for x in events.search(platform="beta")))

    def test_audit_and_exports_carry_platform(self):
        cs = self._two_platform_cases("aud", "审计与导出隔离测试内容")
        self.assertEqual(db.one("SELECT platform_id FROM audit WHERE case_id=? LIMIT 1", (cs["acme"]["id"],))["platform_id"], "acme")
        self.assertEqual(db.one("SELECT platform_id FROM audit WHERE action='创建业务平台' AND detail LIKE '%beta%'")["platform_id"], "beta")
        for pid in ("acme", "beta"):
            self.decide(cs[pid]["id"])
            for i, who in enumerate(("staff:l1", "staff:l2")):
                try:
                    labels.add(cs[pid]["id"], "violation", who, rule_id="R-SPAM")
                except Exception:  # noqa: BLE001 - 标注接口签名在不同版本略有不同，只要导出过滤生效即可
                    db.x("INSERT INTO labels(case_id,label,labeler,created_at) VALUES(?,?,?,?)", (cs[pid]["id"], "violation", who, db.now()))
        rows = labels.export(platform="acme")
        self.assertTrue(all(r["platform_id"] == "acme" for r in rows))
        r = self.client.get("/admin/api/labels/export?platform=beta", headers=H())
        self.assertTrue(all(json.loads(x)["platform_id"] == "beta" for x in r.text.splitlines() if x))
        lst = self.client.get("/admin/api/cases?platform=acme", headers=H()).json()["cases"]
        self.assertTrue(lst and all(c["platform_id"] == "acme" for c in lst))

    def test_staff_platform_scope_fail_closed(self):
        cs = self._two_platform_cases("scp", "员工平台范围测试内容")
        dflt = rules.create_case("someone", None, db.one("SELECT id FROM c_posts WHERE platform_id='default' LIMIT 1")["id"], "x", None)
        for cid in (cs["acme"]["id"], dflt["id"]):
            self.client.put(f"/admin/api/assignments/case/{cid}", headers=H(), json={"name": "reviewer"}).raise_for_status()
        r = self.client.put("/admin/api/scopes/reviewer", headers=H(), json={"spec": {"platforms": ["acme"]}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.put("/admin/api/scopes/reviewer", headers=H(), json={"spec": {"platforms": ["nope"]}}).status_code, 400)
        try:
            self.assertTrue(self.client.get("/admin/api/me", headers=H("reviewer")).json()["platform_scoped"])
            self.assertFalse(self.client.get("/admin/api/me", headers=H()).json()["platform_scoped"])
            ids = {c["id"] for c in self.client.get("/admin/api/cases", headers=H("reviewer")).json()["cases"]}
            self.assertIn(cs["acme"]["id"], ids)
            self.assertNotIn(dflt["id"], ids)
            self.assertEqual(self.client.get(f"/admin/api/cases/{dflt['id']}", headers=H("reviewer")).status_code, 404)
            self.assertEqual(self.client.get(f"/admin/api/cases/{cs['acme']['id']}", headers=H("reviewer")).status_code, 200)
            # 不支持按平台隔离的接口：一律拒绝
            for path in ("/admin/api/dashboard", "/admin/api/stats", "/admin/api/labels/export", "/admin/api/vectors-search?q=x", "/admin/api/events",
                         "/admin/api/search?q=x"):
                self.assertEqual(self.client.get(path, headers=H("reviewer")).status_code, 403, path)
            q = self.client.get("/admin/api/review/queue", headers=H("reviewer")).json()["items"]
            self.assertTrue(all(x["platform_id"] == "acme" for x in q))
            # 管理员不受平台范围限制
            ids = {c["id"] for c in self.client.get("/admin/api/cases", headers=H()).json()["cases"]}
            self.assertTrue({cs["acme"]["id"], dflt["id"]} <= ids)
        finally:
            self.client.put("/admin/api/scopes/reviewer", headers=H(), json={"spec": None})
            staff_access.set_scope("reviewer", None, "test")


class P3Events(Base):
    def test_record_numbers_survive_concurrency_and_removed_rows(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        deleted = db.create_ticket("number-fixture", 0, "other", "临时工单", "")
        db.x("DELETE FROM tickets WHERE id=?", (deleted["id"],))
        together = Barrier(2)

        def create(i):
            together.wait(10)
            ticket = db.create_ticket(f"number-{i}", 0, "other", "并发工单", "")
            case = rules.create_case(f"number-{i}", None, "P1002", "编号测试", ticket["id"])
            rules.update_case(case["id"], status="executed")
            appeal = rules.create_appeal(rules.get_case(case["id"]), None, "编号测试", ticket["id"])
            event = events.add("active", "manual", "case", str(case["id"]), {}, "staff:fixture")
            self.assertTrue(all(row["no"] for row in (ticket, case, appeal, event)))
            self.assertIsNone(events.add("active", "manual", "case", str(case["id"]), {}, "staff:fixture"))
            return [row["no"] for row in (ticket, case, appeal, event)]

        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(create, (1, 2)))
        numbers = {number for row in records for number in row}
        self.assertEqual(len(numbers), 8)
        self.assertNotIn(deleted["no"], numbers)

    def test_signature_replay_and_idempotency(self):
        body = {"event_id": "sig-1", "type": "user.upsert", "data": {"id": "sig-user"}}
        self.assertEqual(self.signed("acme", "POST", "/v1/events", body).status_code, 200)
        r = self.signed("acme", "POST", "/v1/events", body)
        self.assertTrue(r.json()["idempotent"])
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {**body, "data": {"id": "other"}}).status_code, 409)
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {**body, "event_id": "sig-2"}, ts=time.time() - 1000).status_code, 401)
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {**body, "event_id": "sig-3"},
                                     secret=platforms.secret("beta", "events")).status_code, 401)
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {**body, "event_id": "sig-4"},
                                     secret=platforms.secret("acme", "user_token")).status_code, 401)
        self.assertEqual(self.signed("default", "POST", "/v1/events", {**body, "event_id": "sig-5"}).status_code, 401)
        # 签名绑定方法和路径：拿事件签名去调别的接口无效
        raw = json.dumps({**body, "event_id": "sig-6"}).encode()
        ts = str(int(time.time()))
        sig = events_api.sign(platforms.secret("acme", "events"), ts, "POST", "/v1/events", raw)
        r = self.client.post("/v1/outbox/ack", content=raw, headers={"X-CA-Platform": "acme", "X-CA-Timestamp": ts, "X-CA-Signature": sig})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {"event_id": "sig 7", "type": "user.upsert", "data": {}}).status_code, 400)
        self.assertEqual(self.signed("acme", "POST", "/v1/events", {"event_id": "sig-8", "type": "drop.table", "data": {}}).status_code, 400)

    def test_report_flow_recommendation_push_only(self):
        self.event("acme", "flow-c", "content.upsert", {"id": "f1", "kind": "post", "author": "spammer", "content": "加微信 abc123456 代购"})
        r = self.event("acme", "flow-r", "report.created", {"reporter": "good", "target": {"kind": "content", "id": "f1"},
                                                              "reason": "广告"})
        no = r.json()["case_no"]
        self.assertEqual(self.signed("beta", "GET", f"/v1/cases/{no}").status_code, 404, "其他平台查不到")
        got = self.signed("acme", "GET", f"/v1/cases/{no}").json()
        self.assertEqual((got["status"], got["external_write"], got["target"]["id"]), ("received", False, "f1"))
        c = rules.case_by_no(no)
        rules.update_case(c["id"], status="pending_review")
        ok = rules.execute(c["id"], "R-SPAM", "remove_content", "staff:admin", "测试")
        self.assertTrue(ok)
        items = [x for x in outbox.pull("acme") if x["payload"].get("case_no") == no]
        rec = [x for x in items if x["kind"] == "case.recommendation"]
        self.assertTrue(rec)
        self.assertFalse(rec[0]["payload"]["external_write"])
        self.assertEqual(rec[0]["payload"]["accused"], "spammer")
        self.assertFalse([x for x in outbox.pull("beta") if x["payload"].get("case_no") == no])
        notes = [x for x in outbox.pull("acme") if x["kind"] == "user.notify" and x["payload"]["user"] == "spammer"]
        self.assertTrue(notes, "处罚通知交给平台投递")
        self.assertEqual(self.signed("acme", "GET", f"/v1/cases/{no}").json()["recommendation"]["penalty"], "remove_content")
        # 申诉：只能本平台、本人
        self.assertEqual(self.event("beta", "ap-x", "appeal.created", {"case_no": no, "appellant": "spammer", "reason": "x"}).status_code, 404)
        self.assertEqual(self.event("acme", "ap-y", "appeal.created", {"case_no": no, "appellant": "good", "reason": "x"}).status_code, 404)
        r = self.event("acme", "ap-z", "appeal.created", {"case_no": no, "appellant": "spammer", "reason": "误判"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(rules.case_by_no(r.json()["appeal_no"])["platform_id"], "acme")
        # 拉取 + 确认
        ids = [x["id"] for x in outbox.pull("acme")]
        self.assertEqual(self.signed("acme", "POST", "/v1/outbox/ack", {"ids": ids}).json()["acked"], len(ids))
        self.assertEqual(self.signed("beta", "POST", "/v1/outbox/ack", {"ids": ids}).json()["acked"], 0)

    def test_push_delivery_signed_with_backoff(self):
        self.client.post("/admin/api/platforms/beta", headers=H(), json={"callback_url": "http://127.0.0.1:9/cb"}).raise_for_status()
        oid = outbox.enqueue("beta", "case.status", {"case_no": "X1"})
        seen = []

        def ok_post(url, body, headers):
            seen.append((url, body, headers))
            return 200
        outbox.deliver_due(post=ok_post)
        url, body, hdr = next(s for s in seen if json.loads(s[1])["id"] == oid)
        self.assertEqual(hdr["X-CA-Signature"], outbox.sign(platforms.secret("beta", "events"), hdr["X-CA-Timestamp"], body))
        self.assertEqual(db.one("SELECT status FROM platform_outbox WHERE id=?", (oid,))["status"], "sent")
        oid2 = outbox.enqueue("beta", "case.status", {"case_no": "X2"})
        for _ in range(outbox.MAX_ATTEMPTS):
            db.x("UPDATE platform_outbox SET next_at=? WHERE id=?", (db.now(), oid2))
            outbox.deliver_due(post=lambda *a: 500)
        self.assertEqual(db.one("SELECT status FROM platform_outbox WHERE id=?", (oid2,))["status"], "dead")
        self.assertEqual(self.client.post(f"/admin/api/platforms/outbox/{oid2}/retry", headers=H()).json()["status"], "pending")
        self.client.post("/admin/api/platforms/beta", headers=H(), json={"callback_url": ""}).raise_for_status()

    def test_acknowledged_callback_is_not_requeued(self):
        pid = "callback-ack-race"
        platforms.create(pid, "ACK regression", "test", callback_url="http://127.0.0.1:9/cb")
        for response, attempts in ((503, 0), (503, outbox.MAX_ATTEMPTS - 1), (200, 0)):
            with self.subTest(response=response, attempts=attempts):
                oid = outbox.enqueue(pid, "case.status", {"case_no": "X1"})
                db.x("UPDATE platform_outbox SET attempts=? WHERE id=?", (attempts, oid))
                receipt = {}

                def callback(_url, body, _headers):
                    if json.loads(body)["id"] == oid:
                        self.assertEqual(outbox.ack(pid, [oid]), 1)
                        receipt.update(db.one("SELECT * FROM platform_outbox WHERE id=?", (oid,)))
                    return response

                outbox.deliver_due(post=callback)
                self.assertEqual(receipt["status"], "sent")
                self.assertEqual(db.one("SELECT * FROM platform_outbox WHERE id=?", (oid,)), receipt)
                self.assertEqual(outbox.pull(pid), [])
                with self.assertRaises(ValueError):
                    outbox.retry(oid, "test")

        oid = outbox.enqueue(pid, "case.status", {"case_no": "X2"})
        outbox.deliver_due(post=lambda *_: 503)
        self.assertEqual(outbox.ack(pid, [oid]), 1)
        self.assertEqual(db.one("SELECT status,last_error FROM platform_outbox WHERE id=?", (oid,)),
                         {"status": "sent", "last_error": ""})


class P4Adapters(Base):
    def test_sdk_interoperates(self):
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("ca_client", Path(main.config.SERVER_DIR).parent / "examples" / "generic-platform" / "ca_client.py")
        sdk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sdk)

        def transport(method, url, headers, body):
            path = url.split("testserver", 1)[1]
            r = self.client.request(method, path, content=body or None, headers=headers)
            return r.status_code, r.json()
        c = sdk.Client("http://testserver", "acme", platforms.secret("acme", "events"), transport=transport)
        self.assertEqual(c.upsert_content("sdk-c1", "sdk1", "sdkauthor", "SDK 推送的内容")[0], 200)
        st, body = c.report("sdk-r1", "sdkrep", "content", "sdk1", "测试")
        self.assertEqual(st, 200, body)
        self.assertEqual(c.report("sdk-r1", "sdkrep", "content", "sdk1", "测试")[1]["case_no"], body["case_no"])
        self.assertEqual(c.case(body["case_no"])[1]["status"], "received")
        tok = sdk.issue_user_token("acme", "sdk-user", platforms.secret("acme", "user_token"))
        self.assertEqual(self.client.post("/api/login", json={"platform_token": tok}).status_code, 200)
        raw = b'{"id":1}'
        ts = str(int(time.time()))
        hdr = {"X-CA-Timestamp": ts, "X-CA-Signature": outbox.sign(platforms.secret("acme", "events"), ts, raw)}
        self.assertTrue(sdk.verify_callback(platforms.secret("acme", "events"), hdr, raw))
        self.assertFalse(sdk.verify_callback(platforms.secret("beta", "events"), hdr, raw))

    def test_readonly_adapter_boundaries_and_sync(self):
        from app import adapters
        self.client.post("/admin/api/platforms", headers=H(), json={"id": "ro", "name": "只读平台"}).raise_for_status()
        bad = [{"base_url": "http://ro.example.com"}, {"base_url": "https://ro.example.com/?token=abc"},
               {"base_url": "https://ro.example.com", "token_env": "abc-secret-token-value"},
               {"base_url": "https://ro.example.com", "poll_minutes": -1}, {"base_url": "https://ro.example.com", "x": 1}]
        for cfg in bad:
            r = self.client.post("/admin/api/platforms/ro", headers=H(), json={"adapter": "http_readonly", "config": cfg})
            self.assertEqual(r.status_code, 400, cfg)
        self.assertEqual(self.client.post("/admin/api/platforms/ro", headers=H(), json={"adapter": "local"}).status_code, 400)
        self.assertEqual(self.client.post("/admin/api/platforms/ro", headers=H(), json={"adapter": "http_readonly"}).status_code, 400,
                         "切换为只读适配器必须同时给出合法配置")
        os.environ["RO_PLATFORM_TOKEN"] = "ro-test-token-value"
        r = self.client.post("/admin/api/platforms/ro", headers=H(), json={"adapter": "http_readonly", "config": {
            "base_url": "https://ro.example.com/api", "token_env": "RO_PLATFORM_TOKEN"}})
        self.assertEqual(r.status_code, 200, r.text)
        pages = {"": {"items": [{"event_id": "ro-1", "type": "content.upsert", "data": {"id": "r1", "kind": "post", "author": "ra",
                                                                                         "content": "只读拉取的内容"}},
                                {"event_id": "ro-2", "type": "report.created", "data": {"reporter": "rb", "target": {"kind": "content", "id": "r1"},
                                                                                          "reason": "广告"}},
                                {"event_id": "ro-bad", "type": "nope", "data": {}}], "next_cursor": "c2"},
                 "c2": {"items": [{"event_id": "ro-3", "type": "user.upsert", "data": {"id": "rc"}}], "next_cursor": ""}}
        seen = []

        def transport(url, headers):
            seen.append((url, headers))
            q = dict(x.split("=", 1) for x in url.split("?", 1)[1].split("&") if "=" in x)
            return pages[q.get("cursor", "")]
        out = adapters.sync("ro", "staff:admin", transport)
        self.assertEqual((out["pulled"], out["rejected"]), (3, 1), out)
        self.assertTrue(all(u.startswith("https://ro.example.com/api/events?") for u, _ in seen))
        self.assertEqual(seen[0][1]["Authorization"], "Bearer ro-test-token-value")
        self.assertEqual(cm.get_content("ro:r1")["platform_id"], "ro")
        self.assertEqual(adapters.state("ro")["cursor"], "")
        out2 = adapters.sync("ro", "staff:admin", transport)  # 游标走完后重新从头拉：已处理的事件按幂等跳过
        self.assertEqual(out2["pulled"], 0)
        blob = json.dumps(db.q("SELECT detail FROM audit WHERE platform_id='ro'")) + json.dumps(platforms.get("ro"))
        self.assertNotIn("ro-test-token-value", blob, "访问令牌不能落库或进审计")
        src = adapters.ReadOnlyEventSource(platforms.get("ro")["config"], transport)
        for call in (lambda: src.request("POST", "/events"), lambda: src.request("DELETE", "/events"), lambda: src.get("/users", {})):
            with self.assertRaises(PermissionError):
                call()
        # 拉取失败：记录错误，不抛出，游标不丢
        adapters.sync("ro", "staff:admin", lambda u, h: (_ for _ in ()).throw(OSError("down")))
        self.assertIn("OSError", adapters.state("ro")["last_error"])
        self.assertEqual(adapters.due(), [], "默认不定时拉取")
        self.assertEqual(self.client.post("/admin/api/platforms/acme/sync", headers=H()).status_code, 400)
        os.environ.pop("RO_PLATFORM_TOKEN", None)

    def test_overlapping_pulls_keep_newest_cursor(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from urllib.parse import parse_qs, urlsplit

        from app import adapters

        for suffix, final_cursor in (("advanced", "after-two"), ("reset", "")):
            with self.subTest(final_cursor=final_cursor):
                pid = f"cursor-{suffix}"
                platforms.create(pid, "Cursor regression", "test")
                platforms.update(pid, "test", adapter="http_readonly", config_={"base_url": "https://ro.example.invalid"})
                pages = {
                    "": {"items": [{"event_id": "first", "type": "user.upsert", "data": {"id": "u1"}}],
                         "next_cursor": "after-one"},
                    "after-one": {"items": [{"event_id": "second", "type": "user.upsert", "data": {"id": "u2"}}],
                                  "next_cursor": final_cursor},
                }
                started, resume = Event(), Event()

                def transport(url, _headers):
                    cursor = parse_qs(urlsplit(url).query).get("cursor", [""])[0]
                    return pages[cursor]

                def slow_transport(url, headers):
                    started.set()
                    if not resume.wait(10):
                        raise TimeoutError("slow poll fixture")
                    return transport(url, headers)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    slow = pool.submit(adapters.sync, pid, transport=slow_transport, max_pages=1)
                    try:
                        self.assertTrue(started.wait(10))
                        self.assertEqual(adapters.sync(pid, transport=transport, max_pages=2)["pulled"], 2)
                    finally:
                        resume.set()
                    self.assertEqual(slow.result(timeout=10)["duplicates"], 1)
                self.assertEqual(adapters.state(pid)["cursor"], final_cursor)
                self.assertEqual(adapters.state(pid)["pulled"], 2)
                self.assertEqual(db.one("SELECT COUNT(*) n FROM platform_events WHERE platform_id=?", (pid,))["n"], 2)


class AdminPage(unittest.TestCase):
    """后台「业务平台」页：入口受 platform.read 控制，只调用已有的平台接口，管理按钮受 platform.manage 控制。"""

    def test_platform_page_wired_to_existing_routes(self):
        import re
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "admin" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<button data-tab="platforms">业务平台</button>', html)
        self.assertIn('platforms: "platform.read"', html)
        self.assertIn("platforms: platformsView", html)
        body = html.split("async function platformsView()")[1].split("async function opsView()")[0]
        self.assertIn('ME.perms.includes("platform.manage")', body)
        routes = list(main.app.openapi()["paths"])
        found = re.findall(r'["`](/admin/api/platforms[^"`?]*)', body)
        self.assertGreaterEqual(len(found), 5)
        for path in found:
            concrete = re.sub(r"\$\{[^}]+\}", "x", path)
            self.assertTrue(any(re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", rt), concrete) for rt in routes), path)


if __name__ == "__main__":
    unittest.main(verbosity=1)
