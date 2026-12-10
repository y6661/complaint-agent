"""End-to-end check of the Windows installer (V2.1 P8): install, start, first-run setup, installer upgrade,
V2.0 -> V2.1 data upgrade, downgrade refusal, uninstall with data kept, reinstall reusing data.

    server\\.venv\\Scripts\\python -I installer\\verify_install.py dist\\ComplaintAgent-Setup-<VERSION>-x64.exe

Everything runs in a throw-away sandbox under %TEMP% with a scrubbed environment: PATH holds only Windows
system folders (no Python), PYTHONHOME/PYTHONPATH are unset, LOCALAPPDATA points into the sandbox (so the
launcher's data dir is sandboxed too). Installs are per-user (/CURRENTUSER) into the sandbox and are
uninstalled at the end. The server listens on 127.0.0.1:8795 so a dev server on 8790 is not disturbed.

Limits (say so in docs): this is the same Windows user profile, not a fresh VM; Start-menu shortcuts and the
HKCU uninstall entry are real for the duration of the run; SmartScreen is not exercised (local files carry no
Mark-of-the-Web).
"""
from __future__ import annotations

import hashlib
from http.cookiejar import CookieJar
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid
import winreg
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8795
# V2.4: the B edition (ComplaintAgent-B-Setup-*.exe) is a separate product; picked from the installer's file name.
EDITION = "b" if any("ComplaintAgent-B-Setup" in a for a in sys.argv[1:]) else "standard"
APP_ID = ("{9B3E51D7-2C84-4A6F-8E1B-7D05C9A3F462}_is1" if EDITION == "b" else "{4F7C2B9E-6A1D-4C3E-9B58-2E0D7A61C0F5}_is1")
DATA_NAME = "ComplaintAgentB" if EDITION == "b" else "ComplaintAgent"
RESULTS: list[tuple[str, bool, str]] = []
# Expected product / schema version come from the code being shipped, so the check never goes stale.
_VER_SRC = (ROOT / "server" / "app" / "version.py").read_text(encoding="utf-8")
VERSION = re.search(r'^VERSION = "([^"]+)"', _VER_SRC, re.M).group(1)
SCHEMA = int(re.search(r"^SCHEMA = (\d+)", _VER_SRC, re.M).group(1))


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)
    return ok


class Sandbox:
    def __init__(self):
        self.root = Path(tempfile.gettempdir()) / ("ca-verify-" + uuid.uuid4().hex[:10])
        self.app = self.root / "app"
        self.lad = self.root / "localappdata"
        self.data = self.lad / DATA_NAME / "data"
        self.lad.mkdir(parents=True)
        win = os.environ.get("SystemRoot", r"C:\Windows")
        keep = ("SystemRoot", "windir", "SystemDrive", "TEMP", "TMP", "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE",
                "HOMEPATH", "APPDATA", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "CommonProgramFiles",
                "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PUBLIC", "ALLUSERSPROFILE")
        self.env = {k: os.environ[k] for k in keep if k in os.environ}
        self.env.update(PATH=f"{win}\\system32;{win};{win}\\System32\\Wbem;{win}\\System32\\WindowsPowerShell\\v1.0",
                        LOCALAPPDATA=str(self.lad), CA_PORT=str(PORT), PYTHONIOENCODING="utf-8")

    def run(self, args, timeout=600, env=None, **kw):
        return subprocess.run(args, env=env or self.env, timeout=timeout, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", **kw)


def http(method: str, path: str, body=None, jar=None, timeout=5):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)) if jar is not None else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


class LocalJar(CookieJar):
    """The admin cookie is Secure in production; browsers accept Secure cookies on http://127.0.0.1, urllib does not."""

    def add_cookie_header(self, request):
        for c in self:
            c.secure = False
        super().add_cookie_header(request)

    def extract_cookies(self, response, request):
        super().extract_cookies(response, request)
        for c in self:
            c.secure = False


def wait_health(up=True, secs=60):
    end = time.time() + secs
    while time.time() < end:
        s, d = http("GET", "/health", timeout=2)
        if up and s == 200:
            return d
        if not up and s == 0:
            return True
        time.sleep(0.5)
    return None


def start(sb: Sandbox, data_dir: Path | None = None) -> subprocess.Popen:
    env = dict(sb.env)
    if data_dir:
        env["DATA_DIR"] = str(data_dir)
    return subprocess.Popen([str(sb.app / "python" / "python.exe"), str(sb.app / "launcher.py"), "--no-browser", "--no-pause"],
                            env=env, cwd=str(sb.app), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)


def launcher(sb: Sandbox, *args, data_dir: Path | None = None):
    env = dict(sb.env)
    if data_dir:
        env["DATA_DIR"] = str(data_dir)
    return sb.run([str(sb.app / "python" / "python.exe"), str(sb.app / "launcher.py"), *args], env=env, timeout=60)


def install(sb: Sandbox, exe: Path, tag: str):
    r = sb.run([str(exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", f"/DIR={sb.app}",
                f"/LOG={sb.root / ('install-' + tag + '.log')}"])
    return r.returncode


def uninstall(sb: Sandbox, tag: str):
    unins = sorted(sb.app.glob("unins*.exe"))
    if not unins:
        return -1
    r = sb.run([str(unins[-1]), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={sb.root / ('uninstall-' + tag + '.log')}"])
    # the uninstaller copies itself to %TEMP% and returns early; wait for {app}\python to disappear
    end = time.time() + 120
    while time.time() < end and (sb.app / "python").exists():
        time.sleep(1)
    return r.returncode


def reg_version():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + APP_ID) as k:
            return winreg.QueryValueEx(k, "DisplayVersion")[0]
    except OSError:
        return None


def tree(p: Path) -> dict:
    return {str(f.relative_to(p)): f.stat().st_size for f in p.rglob("*") if f.is_file()} if p.exists() else {}


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def make_v20_data(sb: Sandbox) -> Path:
    """V2.0 data: run the last V2.0 commit (310adaa, override with CA_V20_REF) once against an empty data dir."""
    src = sb.root / "v20src"
    src.mkdir()
    arc = sb.root / "v20.tar"
    subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(arc), os.environ.get("CA_V20_REF", "310adaa"), "server/app", "server/knowledge",
                    "server/mockdata", "server/rules.default.json", "server/admin"], check=True)
    with tarfile.open(arc) as t:
        t.extractall(src, filter="data")
    data = sb.root / "v20data"
    env = {**os.environ, "DATA_DIR": str(data), "SCHEDULER_ENABLED": "0", "APP_ENV": "test", "ADMIN_TOKEN": "v20-admin-token-0123456789",
           "LLM_API_KEY": "", "DEEPSEEK_API_KEY": "", "PYTHONIOENCODING": "utf-8"}
    env.pop("DEMO_MODE", None)
    code = ("import app.main\nfrom app import rules, db\nrules.audit(0, 'v20-verify', '后台登录', {'n': 1})\n"
            "print(db.one('select count(*) n from audit')['n'])")
    # The V2.0 code runs on the interpreter running this check (the dev venv, which has the server dependencies),
    # so the check also works from a separate build worktree that has no .venv of its own.
    r = subprocess.run([sys.executable, "-c", code], cwd=str(src / "server"),
                       env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if r.returncode:
        print(r.stdout[-2000:], r.stderr[-2000:])
        raise SystemExit("could not create V2.0 data")
    return data


def main(argv):
    new = Path(argv[0]).resolve()
    iscc = Path(os.environ.get("ISCC") or Path.home() / "ca-build" / "inno" / "ISCC.exe")
    # The upgrade test re-packages build\win\app as an "older" installer, so the staging dir must hold the same
    # edition as the installer under test (building the other edition afterwards overwrites it).
    staged_b = (ROOT / "build" / "win" / "app" / "edition.json").exists()
    if staged_b != (EDITION == "b"):
        print(f"build\\win\\app holds the {'b' if staged_b else 'standard'} edition but the installer under test is {EDITION}: "
              f"rebuild with installer\\build.ps1{' -Edition b' if EDITION == 'b' else ''} right before verifying it.")
        return 2
    sb = Sandbox()
    print("sandbox:", sb.root)
    procs = []
    try:
        # 0. clean environment really has no Python
        r = sb.run(["cmd", "/c", "where python python3"], timeout=30)
        check("clean env: no python on PATH", r.returncode != 0, (r.stdout or "").strip()[:120])
        r = sb.run(["cmd", "/c", "where py"], timeout=30)
        if r.returncode == 0:  # the py.exe launcher lives in C:\Windows on this machine; the app never calls it
            print("note: py.exe launcher present in Windows dir:", r.stdout.strip())
        check("clean env: no PYTHONHOME/PYTHONPATH", not any(k.upper().startswith("PYTHON") and k.upper() != "PYTHONIOENCODING"
                                                              for k in sb.env))

        # 1. an "older" installer from the same staging dir (only the version differs) to exercise installer upgrade
        r = subprocess.run([str(iscc), "/Q", "/DAppVersion=2.0.99-verify", "/DVersionNum=2.0.99", f"/DBuildDir={ROOT / 'build' / 'win' / 'app'}",
                            f"/DOutDir={sb.root}", f"/DEdition={EDITION}", str(ROOT / "installer" / "ComplaintAgent.iss")],
                           capture_output=True, text=True)
        old = sb.root / ("ComplaintAgent-B-Setup-2.0.99-verify-x64.exe" if EDITION == "b" else "ComplaintAgent-Setup-2.0.99-verify-x64.exe")
        check("build older installer for upgrade test", r.returncode == 0 and old.exists(), r.stderr[-300:])

        # 2. fresh install
        check("install (old) exit 0", install(sb, old, "old") == 0)
        check("installed files", all((sb.app / p).exists() for p in ("python/python.exe", "launcher.py", "server/app/main.py",
                                                                     "server/knowledge", "LICENSE", "research/plan_b/cognition.py",
                                                                     "b_core/investigator.py")))
        check("edition marker", (sb.app / "edition.json").exists() == (EDITION == "b"), EDITION)
        check("no data / secrets in program dir", not any(n.endswith((".db", "secret.key", "config.local.json", ".env"))
                                                          for n in tree(sb.app)))
        check("uninstall entry version", reg_version() == "2.0.99-verify", str(reg_version()))
        r = sb.run([str(sb.app / "python" / "python.exe"), "-c",
                    "import sys, json; print(json.dumps([sys.prefix, sys.base_prefix, sys.executable] + sys.path))"])
        paths = json.loads(r.stdout or "[]")
        inside = [x for x in paths if x and not os.path.normcase(x).startswith(os.path.normcase(str(sb.app / "python")))]
        check("bundled Python is self-contained (prefix and sys.path inside the install's python folder)", bool(paths) and not inside,
              ", ".join(inside)[:300])
        before = tree(sb.app)

        # 3. start, first-run setup, create data
        procs.append(p := start(sb))
        h = wait_health()
        check("starts with bundled Python", bool(h), json.dumps(h, ensure_ascii=False) if h else "no /health")
        check("first run requires setup", bool(h) and h.get("setup_required") is True)
        check("data dir under LOCALAPPDATA", (sb.data / "complaint.db").exists() and (sb.data / "knowledge").is_dir())
        check("pid file written", (sb.data / "server.pid").exists())
        code = (sb.data / "setup-code.txt").read_text(encoding="utf-8").strip()
        pw = "Vf-" + secrets.token_urlsafe(18)
        s, _ = http("POST", "/setup/api/complete", {"code": code, "admin_password": pw, "app_env": "production",
                                                     "community_name": "Verify Community"})
        check("setup completes", s == 200, str(s))
        check("setup applied live", (wait_health() or {}).get("setup_required") is False)
        jar = LocalJar()
        check("admin login", http("POST", "/admin/api/login", {"password": pw}, jar)[0] == 200)
        s, _ = http("POST", "/admin/api/platforms", {"id": "verify-shop", "name": "Verify Shop"}, jar)
        check("create platform", s == 200, str(s))
        s, d = http("GET", "/admin/api/onboarding", None, jar)
        want = "b" if EDITION == "b" else "a"
        check(f"onboarding page: {want.upper()} decides cases", s == 200 and (d or {}).get("agent", {}).get("primary") == want,
              str((d or {}).get("agent")))
        s, d = http("POST", "/admin/api/onboarding/agent", {"primary": "a" if want == "b" else "b"}, jar)
        check("switch agent from onboarding page", s == 200 and (d or {}).get("primary") != want, str(d))
        http("POST", "/admin/api/onboarding/agent", {"primary": want}, jar)
        check("program dir unchanged while running", tree(sb.app) == before)

        # 4. installer upgrade while the server is running
        check("upgrade install exit 0", install(sb, new, "upgrade") == 0)
        check("upgrade stopped the running server", p.wait(timeout=30) is not None and wait_health(up=False, secs=10))
        check(f"uninstall entry now {VERSION}", reg_version() == VERSION, str(reg_version()))
        check("data kept across upgrade", (sb.data / "config.local.json").exists() and (sb.data / "complaint.db").exists())
        procs.append(p := start(sb))
        h = wait_health()
        check("restarts after upgrade, no setup needed", bool(h) and h.get("setup_required") is False)
        jar = LocalJar()
        check("same password still works", http("POST", "/admin/api/login", {"password": pw}, jar)[0] == 200)
        s, d = http("GET", "/admin/api/platforms", None, jar)
        ids = [x.get("id") for x in (d or {}).get("platforms", [])] if s == 200 else []
        check("platform data survived upgrade", "verify-shop" in ids, str(ids))

        # 5. launcher --stop only kills this install's server
        fake = sb.root / "fake-data"
        fake.mkdir()
        (fake / "server.pid").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        r = launcher(sb, "--stop", data_dir=fake)
        check("--stop refuses a pid that is not this install's python", "nothing killed" in r.stdout, r.stdout.strip())
        r = launcher(sb, "--stop")
        check("--stop stops the server", r.returncode == 0 and bool(wait_health(up=False, secs=15)), r.stdout.strip())
        p.wait(timeout=15)

        # 6. V2.0 data -> V2.1: backup before migration, then migrate
        v20 = make_v20_data(sb)
        check("V2.0 data has no version marker", not (v20 / "version.json").exists())
        procs.append(p := start(sb, v20))
        h = wait_health(secs=90)
        check("opens V2.0 data", bool(h))
        backups = list((v20 / "backups").glob(f"pre-upgrade-schema0-to{SCHEMA}-*.db"))
        check("pre-upgrade backup created", len(backups) == 1, ", ".join(b.name for b in backups))
        marker = json.loads((v20 / "version.json").read_text(encoding="utf-8")) if (v20 / "version.json").exists() else {}
        check("version marker written", marker.get("schema") == SCHEMA, str(marker))
        launcher(sb, "--stop", data_dir=v20)
        p.wait(timeout=15)
        con = sqlite3.connect(v20 / "complaint.db")
        n = con.execute("select count(*) from audit where actor='v20-verify'").fetchone()[0]
        cols = [r[1] for r in con.execute("pragma table_info(audit)")]
        con.close()
        check("V2.0 rows kept and migrated", n == 1 and "platform_id" in cols, f"rows={n}")
        bcon = sqlite3.connect(backups[0]) if backups else None
        check("backup is the un-migrated V2.0 DB", bool(bcon) and "platform_id" not in
              [r[1] for r in bcon.execute("pragma table_info(audit)")])
        if bcon:
            bcon.close()

        # 7. downgrade refusal: data marked by a newer schema must not be opened
        newer = sb.root / "newer-data"
        shutil.copytree(sb.data, newer, ignore=shutil.ignore_patterns("server.pid"))
        (newer / "version.json").write_text(json.dumps({"schema": 99, "version": "9.9.9"}), encoding="utf-8")
        h0 = sha(newer / "complaint.db")
        procs.append(p := start(sb, newer))
        try:
            out, _ = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            out = b""
        check("refuses newer data", p.returncode not in (0, None) and not wait_health(secs=2), f"rc={p.returncode}")
        check("newer data untouched", sha(newer / "complaint.db") == h0)

        # 8. uninstall while running: server stopped, program removed, data kept
        procs.append(p := start(sb))
        check("running before uninstall", bool(wait_health()))
        db_before = (sb.data / "complaint.db").stat().st_size
        check("uninstall exit 0", uninstall(sb, "1") == 0)
        check("uninstall stopped the server", bool(wait_health(up=False, secs=20)))
        check("program files removed", not (sb.app / "python").exists() and not (sb.app / "server").exists())
        check("uninstall entry removed", reg_version() is None)
        check("data kept after uninstall", (sb.data / "complaint.db").exists() and (sb.data / "config.local.json").exists()
              and (sb.data / "complaint.db").stat().st_size >= db_before)

        # 9. reinstall reuses the kept data
        check("reinstall exit 0", install(sb, new, "reinstall") == 0)
        procs.append(p := start(sb))
        h = wait_health()
        check("reinstall reuses data (no setup)", bool(h) and h.get("setup_required") is False)
        jar = LocalJar()
        check("reinstall: old password works", http("POST", "/admin/api/login", {"password": pw}, jar)[0] == 200)
        launcher(sb, "--stop")
        check("final uninstall exit 0", uninstall(sb, "2") == 0)
    finally:
        for q in procs:
            if q.poll() is None:
                q.kill()
        if reg_version() is not None and sorted(sb.app.glob("unins*.exe")):
            uninstall(sb, "cleanup")
    bad = [r for r in RESULTS if not r[1]]
    (sb.root / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed. report: {sb.root / 'report.json'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
