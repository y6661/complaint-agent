"""V2.4 接入引导：切换研判 Agent、接入业务平台（令牌只存本机）、导入历史判例（双人确认）。

运行：python -m tests.test_onboarding
"""
import json
import os
import tempfile
import unittest

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["STAFF_TOKENS"] = "rev2:admin:test-rev2-token"
os.environ["LLM_API_KEY"] = "fake"
os.environ["SCHEDULER_ENABLED"] = "0"
for k in ("AGENT_PRIMARY", "CA_EDITION", "AGENT_B_SHADOW"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import agent_b, config, db, lookup, onboarding  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Admin-Token": "test-admin-token"}
H2 = {"X-Admin-Token": "test-rev2-token"}


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.c = TestClient(app)

    def local(self):
        return json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))

    def test_status_lists_steps(self):
        d = self.c.get("/admin/api/onboarding", headers=H).json()
        self.assertEqual([s["key"] for s in d["steps"]], ["agent", "model", "rules", "precedents", "platform"])
        self.assertGreater(d["rules"]["documents"], 0)
        self.assertNotIn("fake", json.dumps(d))            # 模型 Key 不回显

    def test_edition_default_and_switch(self):
        os.environ["CA_EDITION"] = "b"
        try:
            self.assertEqual(agent_b.primary(), "b")         # B 版安装包默认 B
            r = self.c.post("/admin/api/onboarding/agent", headers=H, json={"primary": "a"})
            self.assertEqual(r.json()["primary"], "a")       # 一键切回 A，立即生效
            self.assertEqual(self.local()["env"]["AGENT_PRIMARY"], "a")
            self.c.post("/admin/api/onboarding/agent", headers=H, json={"primary": "b"})
            self.assertEqual(agent_b.primary(), "b")
            self.assertEqual(self.c.post("/admin/api/onboarding/agent", headers=H, json={"primary": "x"}).status_code, 400)
        finally:
            os.environ.pop("CA_EDITION", None)
            os.environ.pop("AGENT_PRIMARY", None)

    def test_env_locked_key_cannot_be_changed(self):
        config.ENV_LOCKED.add("AGENT_PRIMARY")
        try:
            with self.assertRaises(ValueError):
                onboarding.set_local_env({"AGENT_PRIMARY": "b"})
        finally:
            config.ENV_LOCKED.discard("AGENT_PRIMARY")
        with self.assertRaises(ValueError):
            onboarding.set_local_env({"ADMIN_PASSWORD_X": "1"})   # 不在白名单

    def test_connect_platform_keeps_token_local(self):
        body = {"id": "shop", "name": "示例商城", "base_url": "https://api.shop.example/ca", "token": "tok-secret-123",
                "resources": ["contents", "messages", "rules_engine", "similar_cases"], "external_mode": "shadow",
                "label_map": "abuse=R-HARASS"}
        r = self.c.post("/admin/api/onboarding/platform", headers=H, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("keys", r.json())                       # 新平台的推送密钥只在这里出现一次
        cfg = lookup.get_config("shop")
        self.assertEqual(cfg["sources"][0]["token_env"], "LOOKUP_TOKEN_SHOP")
        self.assertEqual(cfg["external"]["label_map"], {"abuse": "R-HARASS"})
        self.assertEqual(os.environ["LOOKUP_TOKEN_SHOP"], "tok-secret-123")
        self.assertEqual(self.local()["env"]["LOOKUP_TOKEN_SHOP"], "tok-secret-123")
        dump = json.dumps(db.q("SELECT * FROM platforms")) + json.dumps(db.q("SELECT * FROM audit"), default=str)
        self.assertNotIn("tok-secret-123", dump)            # 令牌不进数据库、不进审计
        st = self.c.get("/admin/api/onboarding", headers=H).json()
        self.assertNotIn("tok-secret-123", json.dumps(st))
        shop = next(p for p in st["platforms"] if p["id"] == "shop")
        self.assertTrue(shop["token_set"])
        # 再次保存可以不填令牌（沿用），没有资源 / 标签对应错误时拒绝
        body2 = {**body, "token": "", "external_mode": "active"}
        self.assertEqual(self.c.post("/admin/api/onboarding/platform", headers=H, json=body2).status_code, 200)
        self.assertEqual(lookup.get_config("shop")["external"]["mode"], "active")
        self.assertEqual(self.c.post("/admin/api/onboarding/platform", headers=H, json={**body, "resources": []}).status_code, 400)
        self.assertEqual(self.c.post("/admin/api/onboarding/platform", headers=H,
                                     json={**body, "label_map": "abuse=R-NOPE"}).status_code, 400)
        self.assertEqual(self.c.post("/admin/api/onboarding/platform", headers=H,
                                     json={**body, "base_url": "http://evil.example"}).status_code, 400)

    def test_new_platform_needs_token(self):
        r = self.c.post("/admin/api/onboarding/platform", headers=H,
                        json={"id": "forum2", "base_url": "https://f.example", "resources": ["contents"]})
        self.assertEqual(r.status_code, 400)

    def test_import_precedents_needs_second_person(self):
        text = "\n".join([
            json.dumps({"text": "你这种人也配玩摄影？滚出这个圈子", "decision": "violation", "rule": "R-HARASS", "reason": "针对本人"}),
            json.dumps({"text": "构图一般，曝光过度", "decision": "no_violation", "reason": "批评作品"}),
            json.dumps({"text": "x", "decision": "maybe"}),
            "不是 json",
        ])
        r = self.c.post("/admin/api/onboarding/precedents", headers=H, json={"text": text}).json()
        self.assertEqual((r["imported"], r["failed"]), (2, 2))
        st = [x["status"] for x in db.q("SELECT status FROM vec_items WHERE json_extract(meta,'$.batch')=?", (r["batch"],))]
        self.assertEqual(st, ["pending", "pending"])                                  # 待确认，B 还用不到
        ok = self.c.post(f"/admin/api/onboarding/precedents/{r['batch']}/approve", headers=H2)  # 另一人确认
        self.assertEqual(ok.json()["approved"], 2)
        self.assertFalse(ok.json()["self_approved"])
        self.assertTrue(agent_b.precedents_available({"platform_id": "default"}))
        refs = [x["label"] for x in agent_b.precedents({"id": 0, "platform_id": "default", "target_kind": "user",
                                                       "reason": "你这种人也配玩摄影"})]
        self.assertIn("violation", refs)

    def test_admin_can_self_approve_but_others_cannot(self):
        line = json.dumps({"text": "加我微信私聊，带你赚钱", "decision": "violation", "rule": "R-SPAM", "reason": "引流"})
        r = self.c.post("/admin/api/onboarding/precedents", headers=H, json={"text": line}).json()
        with self.assertRaises(ValueError):
            onboarding.approve_batch(r["batch"], "staff:admin", "rule_manager")   # 非管理员不能自己确认
        ok = self.c.post(f"/admin/api/onboarding/precedents/{r['batch']}/approve", headers=H).json()
        self.assertEqual((ok["approved"], ok["self_approved"]), (1, True))
        self.assertTrue(db.one("SELECT 1 FROM audit WHERE action='接入引导：管理员自行确认导入的判例'"))
        row = db.one("SELECT status, json_extract(meta,'$.self_approved') s FROM vec_items WHERE json_extract(meta,'$.batch')=?", (r["batch"],))
        self.assertEqual((row["status"], row["s"]), ("active", 1))


if __name__ == "__main__":
    unittest.main()
