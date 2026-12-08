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
        self.assertIn("-c requirements-core-lock.txt", (SERVER / "requirements.txt").read_text().splitlines())
        raw = (SERVER / "requirements-core-lock.txt").read_bytes()
        raw.decode("ascii")
        for line in raw.decode().splitlines():
            if line and not line.startswith("#"):
                name, ver = line.split("==")
                self.assertEqual(md.version(name), ver, f"{name} 与本机 .venv 不一致")

    def test_admin_routers_import_before_main(self):
        for version in (1, 2, 3, 4, 5, 6, 7, 21):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as data:
                result = run_import(data, code=(
                    f"import sys; from app.admin_v{version} import router; "
                    "assert 'app.main' not in sys.modules; from app import main; "
                    "paths = main.app.openapi()['paths']; "
                    "assert any(getattr(route, 'path', '') in paths for route in router.routes)"
                ))
                self.assertEqual(result.returncode, 0, result.stderr[-1500:])

    def test_independent_vector_and_execution_calls(self):
        for code in (
            "from app import vectors; assert vectors.search('sample', trusted_cases=True) == []",
            "from app import penalty; assert penalty.listing() == []; assert not penalty.verify_result(1)['ok']",
        ):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as data:
                result = run_import(data, code=code)
                self.assertEqual(result.returncode, 0, result.stderr[-1500:])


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


def load_launcher():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ca_launcher", ROOT / "installer" / "launcher.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Installer(unittest.TestCase):
    """V2.1 P8：Windows 安装包。完整的安装 / 升级 / 卸载流程由 installer/verify_install.py 在真实安装包上验证，
    这里检查安装脚本的安全约束和启动器的进程保护（不需要 Inno Setup）。"""

    def test_iss_keeps_data_and_only_touches_program_dir(self):
        raw = (ROOT / "installer" / "ComplaintAgent.iss").read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "含中文，必须 UTF-8 BOM")
        s = raw.decode("utf-8-sig")
        self.assertIn("PrivilegesRequired=lowest", s)
        for sec in ("InstallDelete", "UninstallDelete"):
            body = s.split(f"[{sec}]")[1].split("\n[")[0]
            names = re.findall(r'Name:\s*"([^"]+)"', body)
            self.assertEqual(sorted(names), ['{app}\\python', '{app}\\server'], f"{sec} 只能删程序文件")
        self.assertNotRegex(s.split("[Code]")[0], r"(?i)localappdata\}\\ComplaintAgent\\data\"?\s*;?\s*Flags:.*delete")
        code = s.split("[Code]")[1]
        self.assertIn("not UninstallSilent", code, "静默卸载必须保留数据")
        self.assertIn("MB_DEFBUTTON2", code, "删除数据的默认按钮必须是“否”")
        self.assertEqual(code.count("DelTree("), 1)
        self.assertIn("--stop", code)

    def test_build_script_pins_python_and_disables_user_site(self):
        b = (ROOT / "installer" / "build.ps1").read_bytes()
        b.decode("ascii")
        s = b.decode()
        self.assertRegex(s, r'PythonSha256 = "[0-9a-f]{64}"')
        self.assertIn("Get-FileHash $PythonZip", s)
        self.assertIn("--only-binary=:all:", s)
        self.assertIn("requirements-core-lock.txt", s)
        pth_line = [ln for ln in s.splitlines() if "WriteAllText($pth" in ln][0]
        self.assertNotIn("import site", pth_line, "不能启用 site：用户的 pip --user 包会覆盖内置依赖")
        self.assertIn("refusing to package", s)
        (ROOT / "installer" / "launcher.py").read_bytes().decode("ascii")
        self.assertIn("build/", (ROOT / ".gitignore").read_text(encoding="utf-8"))

    def test_launcher_data_dir_and_port(self):
        L = load_launcher()
        old = {k: os.environ.get(k) for k in ("DATA_DIR", "LOCALAPPDATA", "CA_PORT")}
        try:
            os.environ.pop("DATA_DIR", None)
            os.environ["LOCALAPPDATA"] = r"C:\x\lad"
            self.assertEqual(L.data_dir(), Path(r"C:\x\lad") / "ComplaintAgent" / "data")
            os.environ["DATA_DIR"] = r"D:\ca"
            self.assertEqual(L.data_dir(), Path(r"D:\ca"))
            os.environ["CA_PORT"] = "80"
            with self.assertRaises(SystemExit):
                L.port()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    @unittest.skipUnless(os.name == "nt", "Windows 进程检查")
    def test_launcher_stop_only_kills_its_own_python(self):
        L = load_launcher()
        d = tempfile.mkdtemp(prefix="launcher-stop-")
        old = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = d
        other = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Start-Sleep -Seconds 60"],
                                 stdout=subprocess.DEVNULL)
        ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            Path(d, "server.pid").write_text(json.dumps({"pid": other.pid}), encoding="utf-8")
            self.assertEqual(L.stop(), 0)
            self.assertIsNone(other.poll(), "别的程序（不是本安装的 python.exe）绝不能被结束")
            self.assertFalse(Path(d, "server.pid").exists())
            Path(d, "server.pid").write_text("garbage", encoding="utf-8")
            self.assertEqual(L.stop(), 0)
            self.assertIsNone(other.poll())
            Path(d, "server.pid").write_text(json.dumps({"pid": ours.pid}), encoding="utf-8")
            self.assertEqual(L.stop(), 0)
            self.assertIsNotNone(ours.wait(timeout=15), "本安装的 python.exe 应被结束")
        finally:
            for p in (other, ours):
                if p.poll() is None:
                    p.kill()
                p.wait(timeout=15)
            if old is None:
                os.environ.pop("DATA_DIR", None)
            else:
                os.environ["DATA_DIR"] = old


if __name__ == "__main__":
    unittest.main(verbosity=1)
