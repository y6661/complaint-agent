"""V2.1 P5：演示模式。故意在环境里放一个假的模型密钥，证明演示模式不会用它（不调用模型、不产生费用）。"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["DEMO_MODE"] = "1"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="demo-test-")
os.environ["LLM_API_KEY"] = "sk-fake-key-demo-must-not-use"
os.environ["SCHEDULER_ENABLED"] = "0"
for k in ("APP_ENV", "ADMIN_TOKEN", "STAFF_TOKENS", "WX_APPID", "WX_SECRET"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, demo, llm, main, rules  # noqa: E402


class Demo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctx = TestClient(main.app)
        cls.client = cls.ctx.__enter__()  # 触发启动事件（写入演示数据）

    @classmethod
    def tearDownClass(cls):
        cls.ctx.__exit__(None, None, None)

    def test_no_model_key_and_separate_data(self):
        self.assertEqual(config.LLM_API_KEY, "")
        self.assertEqual(config.APP_ENV, "development")
        self.assertIsInstance(llm.get_llm(), demo.DemoLLM)
        self.assertNotEqual(config.DATA_DIR.resolve(), (config.SERVER_DIR / "data").resolve())

    def test_seeded_and_idempotent(self):
        info = self.client.get("/demo").json()
        self.assertTrue(info["demo"])
        n = db.one("SELECT COUNT(*) n FROM cases")["n"]
        self.assertGreaterEqual(n, 5)
        demo.seed()
        self.assertEqual(db.one("SELECT COUNT(*) n FROM cases")["n"], n)
        self.assertEqual({r["platform_id"] for r in db.q("SELECT platform_id FROM cases")}, {"default", demo.DEMO_PLATFORM})
        r = self.client.post("/admin/api/login", json={"password": "demo-admin"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/admin/api/cases?platform=demo-shop").status_code, 200)
        self.assertEqual(self.client.post("/api/login", json={"platform_token": info["demo_user_token"]}).status_code, 200)

    def test_chat_works_without_model(self):
        tok = self.client.post("/api/login", json={"device_id": "demo-device-1"}).json()["token"]
        r = self.client.post("/api/chat", headers={"Authorization": "Bearer " + tok}, json={"text": "被封号了怎么申诉"})
        self.assertEqual(r.status_code, 200, r.text)
        replies = [m["content"] for m in r.json()["messages"] if m["role"] == "assistant"]
        self.assertTrue(replies and "演示模式" in replies[-1])
        self.assertEqual(db.one("SELECT COUNT(*) n FROM llm_calls")["n"], 0, "演示模式不能有模型调用记录")

    def test_safety_switches_unchanged_and_no_production(self):
        cfg = rules.load_cfg()
        self.assertFalse(cfg.get("auto_punish_authorized"))
        self.assertEqual(cfg.get("auto_enabled_scenes") or {}, {})
        executed = db.q("SELECT no FROM cases WHERE status='executed'")
        self.assertEqual(executed, [], "演示数据不能绕过人工确认直接执行处罚")
        with patch.object(config, "APP_ENV", "production"), patch.object(config, "ADMIN_TOKEN", "x" * 20):
            with self.assertRaises(RuntimeError):
                config.validate_http_config()
        self.assertNotIn("sk-fake", json.dumps(self.client.get("/demo").json()))


if __name__ == "__main__":
    unittest.main(verbosity=1)
