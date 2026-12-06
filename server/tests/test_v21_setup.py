"""V2.1 P6：首次启动配置向导。生产环境、没有任何后台口令时启动 → 只有本机 + 一次性配置码能完成配置。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

os.environ["APP_ENV"] = "production"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="setup-test-")
for k in ("ADMIN_TOKEN", "STAFF_TOKENS", "WX_APPID", "WX_SECRET", "LLM_API_KEY", "DEEPSEEK_API_KEY", "DEMO_MODE"):
    os.environ[k] = ""  # 空值也算「已设置」，避免读到 server/.env 里的正式配置
os.environ["SCHEDULER_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, main, rules, setup_wizard, staff_access  # noqa: E402

setup_wizard.LOCAL_HOSTS = setup_wizard.LOCAL_HOSTS | {"testclient"}  # TestClient 的来源地址；真实运行只认 127.0.0.1 / ::1
GOOD = {"admin_password": "Setup-Test-Passw0rd-xyz", "community_name": "测试社区", "app_env": "production",
        "llm_api_key": "sk-setup-test-secret"}


class Setup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctx = TestClient(main.app)
        cls.client = cls.ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.__exit__(None, None, None)

    def code(self):
        return setup_wizard.CODE_FILE.read_text(encoding="utf-8").strip()

    def test_1_starts_in_setup_mode(self):
        self.assertTrue(setup_wizard.active())
        self.assertEqual(staff_access.staff_table(), {}, "配置前没有任何后台账号，后台无人能登录")
        self.assertTrue(setup_wizard.CODE_FILE.exists())
        page = self.client.get("/setup")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(self.code(), page.text, "配置码不能出现在网页上")
        self.assertIn("/setup", self.client.get("/admin").text)
        self.assertEqual(self.client.post("/admin/api/login", json={"password": ""}).status_code, 401)

    def test_2_remote_and_proxied_requests_refused(self):
        self.assertEqual(self.client.get("/setup", headers={"X-Forwarded-For": "8.8.8.8"}).status_code, 403)
        remote = TestClient(main.app, client=("203.0.113.9", 5000)) if "client" in TestClient.__init__.__code__.co_varnames else None
        if remote is not None:
            self.assertEqual(remote.get("/setup").status_code, 403)

    def test_3_wrong_code_and_validation(self):
        r = self.client.post("/setup/api/complete", json={**GOOD, "code": "WRONG"})
        self.assertEqual(r.status_code, 403)
        for bad in ({"admin_password": "short"}, {"admin_password": "aaaaaaaaaaaaaaaaaaaa"}, {"wx_appid": "wx1"},
                    {"llm_base_url": "http://plain.example.com"}, {"app_env": "prod"}):
            self.assertEqual(self.client.post("/setup/api/complete", json={**GOOD, **bad, "code": self.code()}).status_code, 400, bad)

    def test_4_lockout_regenerates_code(self):
        old = self.code()
        details = [self.client.post("/setup/api/complete", json={**GOOD, "code": "NOPE"}).json()["detail"]
                   for _ in range(setup_wizard.MAX_TRIES)]
        self.assertTrue(any("重新生成" in d for d in details), details)
        self.assertNotEqual(self.code(), old)
        self.assertEqual(self.client.post("/setup/api/complete", json={**GOOD, "code": old}).status_code, 403)

    def test_5_complete_applies_live_and_closes(self):
        r = self.client.post("/setup/api/complete", json={**GOOD, "code": self.code()})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["restart_required"])
        self.assertFalse(setup_wizard.active())
        self.assertFalse(setup_wizard.CODE_FILE.exists())
        self.assertEqual(self.client.get("/setup").status_code, 404, "完成后向导关闭")
        self.assertEqual(self.client.post("/admin/api/login", json={"password": GOOD["admin_password"]}).status_code, 200)
        local = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(local["env"]["COMMUNITY_NAME"], "测试社区")
        audit = json.dumps(db.q("SELECT detail FROM audit WHERE actor='setup'"), ensure_ascii=False)
        self.assertNotIn(GOOD["admin_password"], audit)
        self.assertNotIn("sk-setup-test-secret", audit)
        cfg = rules.load_cfg()
        self.assertFalse(cfg.get("auto_punish_authorized"))

    def test_6_restart_reads_local_config_env_wins(self):
        code = ("import os;os.environ['SCHEDULER_ENABLED']='0';from app import config, setup_wizard;"
                "print(config.ADMIN_TOKEN == %r, config.COMMUNITY_NAME, setup_wizard.active())" % GOOD["admin_password"])
        env = {**os.environ, "ADMIN_TOKEN": "", "COMMUNITY_NAME": "", "PYTHONIOENCODING": "utf-8"}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, encoding="utf-8",
                             cwd=str(config.SERVER_DIR), timeout=120)
        self.assertEqual(out.stdout.split(), ["True", "测试社区", "False"], out.stderr[-500:])
        env["COMMUNITY_NAME"] = "环境变量优先"
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, encoding="utf-8",
                             cwd=str(config.SERVER_DIR), timeout=120)
        self.assertIn("环境变量优先", out.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
