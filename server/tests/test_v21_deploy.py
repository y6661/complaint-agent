"""V2.1 P7 / P9：部署文件的安全约束（静态检查）、升级前自动备份、降级拒绝、打包模式的规则目录。

说明：本机没有 Docker，这里只做静态检查（YAML / Dockerfile 内容），镜像构建和容器运行需要在有 Docker 的环境里验证。
升级与打包模式用子进程在临时数据目录里真实启动导入流程验证。
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SERVER = Path(__file__).resolve().parent.parent
ROOT = SERVER.parent


def run_import(data_dir: str, extra_env: dict | None = None, code: str = "from app import main"):
    env = {**os.environ, "DATA_DIR": data_dir, "APP_ENV": "development", "ADMIN_TOKEN": "test-admin-deploy-1",
           "STAFF_TOKENS": "", "WX_APPID": "", "WX_SECRET": "", "LLM_API_KEY": "", "DEEPSEEK_API_KEY": "",
           "SCHEDULER_ENABLED": "0", "DEMO_MODE": "", "PYTHONIOENCODING": "utf-8", **(extra_env or {})}
    return subprocess.run([sys.executable, "-c", code], env=env, cwd=str(SERVER), capture_output=True, text=True,
                          encoding="utf-8", timeout=300)


class DeployFiles(unittest.TestCase):
    def test_compose_is_locked_down(self):
        c = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        for name, svc in c["services"].items():
            for p in svc.get("ports", []):
                self.assertTrue(str(p).startswith("127.0.0.1:"), f"{name} 端口只能绑本机：{p}")
            self.assertTrue(svc.get("read_only"))
            self.assertEqual(svc.get("cap_drop"), ["ALL"])
            self.assertIn("no-new-privileges:true", svc.get("security_opt", []))
            self.assertTrue(any(str(v).endswith(":/data") for v in svc.get("volumes", [])))
        self.assertEqual(c["services"]["demo"]["profiles"], ["demo"])
        self.assertEqual(c["services"]["demo"]["environment"]["DEMO_MODE"], "1")
        self.assertEqual(c["services"]["demo"]["environment"]["APP_ENV"], "development")
        self.assertFalse(re.search(r"(ADMIN_TOKEN|LLM_API_KEY|WX_SECRET|STAFF_TOKENS)\s*:", raw), "compose 里不能写密钥")

    def test_dockerfile_and_ignore(self):
        d = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(d, r"\nUSER ca\n")
        self.assertIn("CA_PACKAGED=1", d)
        self.assertIn("HEALTHCHECK", d)
        self.assertNotRegex(d, r"COPY\s+server/\.env|COPY\s+server/data|COPY\s+\.\s")
        ig = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        for must in ("**/.env", "server/data/", "AUDIT-001/", "deploy/docker.env", ".git/"):
            self.assertIn(must, ig)
        self.assertIn("deploy/docker.env", (ROOT / ".gitignore").read_text(encoding="utf-8"))
        ex = (ROOT / "deploy" / "docker.env.example").read_text(encoding="utf-8")
        self.assertFalse(re.search(r"^(ADMIN_TOKEN|LLM_API_KEY|WX_SECRET)=\S", ex, re.M), "示例文件不能带真实值")

    def test_core_lock_is_ascii_and_pinned(self):
        import importlib.metadata as md
        raw = (SERVER / "requirements-core-lock.txt").read_bytes()
        raw.decode("ascii")
        for line in raw.decode().splitlines():
            if line and not line.startswith("#"):
                name, ver = line.split("==")
                self.assertEqual(md.version(name), ver, f"{name} 与本机 .venv 不一致")


class Upgrade(unittest.TestCase):
    def test_backup_before_upgrade_and_refuse_downgrade(self):
        d = tempfile.mkdtemp(prefix="upgrade-test-")
        con = sqlite3.connect(os.path.join(d, "complaint.db"))  # 模拟旧版本数据：有库、没有版本记录
        con.execute("CREATE TABLE users (id TEXT PRIMARY KEY, nickname TEXT DEFAULT '', forum_uid TEXT DEFAULT '', created_at TEXT)")
        con.execute("INSERT INTO users(id, created_at) VALUES('wx_old_user', '2026-01-01 00:00:00')")
        con.commit()
        con.close()
        r = run_import(d)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        backups = list(Path(d, "backups").glob("pre-upgrade-schema0-to*.db"))
        self.assertEqual(len(backups), 1)
        b = sqlite3.connect(backups[0])
        self.assertEqual(b.execute("SELECT id FROM users").fetchall(), [("wx_old_user",)])
        self.assertNotIn("platform_id", [c[1] for c in b.execute("PRAGMA table_info(users)")], "备份是迁移前的原样")
        b.close()
        v = json.loads(Path(d, "version.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(v["schema"], 21)
        live = sqlite3.connect(os.path.join(d, "complaint.db"))
        self.assertEqual(live.execute("SELECT platform_id FROM users WHERE id='wx_old_user'").fetchone(), ("default",), "旧数据归默认平台")
        live.close()
        r = run_import(d)  # 再次启动：同版本不再备份
        self.assertEqual(len(list(Path(d, "backups").glob("pre-upgrade-*.db"))), 1)
        Path(d, "version.json").write_text(json.dumps({"schema": 999, "version": "9.9.9"}), encoding="utf-8")
        r = run_import(d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("更新版本", r.stderr)

    def test_packaged_mode_copies_rules_to_data_dir(self):
        d = tempfile.mkdtemp(prefix="packaged-test-")
        r = run_import(d, {"CA_PACKAGED": "1"}, "from app import config, main; print(config.KNOWLEDGE_DIR)")
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(Path(r.stdout.strip().splitlines()[-1]).resolve(), Path(d, "knowledge").resolve())
        self.assertTrue(list(Path(d, "knowledge").glob("*.md")))


if __name__ == "__main__":
    unittest.main(verbosity=1)
