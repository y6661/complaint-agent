"""Complaint Agent Windows launcher (V2.1 P8).

Installed layout ({app} = install dir, read-only for the program):
    {app}\\python\\python.exe     official Python embeddable + bundled wheels
    {app}\\server\\app ...        server code (CA_PACKAGED=1)
    {app}\\launcher.py            this file

Data never lives in {app}: DATA_DIR defaults to %LOCALAPPDATA%\\ComplaintAgent\\data, so upgrades and
uninstalls do not touch it. Environment variables (DATA_DIR, CA_PORT, ...) still win.

    python.exe launcher.py               start on 127.0.0.1:8790 and open the admin page
    python.exe launcher.py --no-browser  start without opening a browser
    python.exe launcher.py --stop        stop the server started from THIS install (pid + exe path checked)
    python.exe launcher.py --status      print /health and exit (0 = running)
    python.exe launcher.py --setup-cli   first-run setup in the console (same as the /setup page)
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server"
PY = Path(sys.executable).resolve()
HOST = "127.0.0.1"


def data_dir() -> Path:
    if os.environ.get("DATA_DIR", "").strip():
        return Path(os.environ["DATA_DIR"].strip())
    base = os.environ.get("LOCALAPPDATA", "").strip() or str(Path.home() / "AppData" / "Local")
    return Path(base) / "ComplaintAgent" / "data"


def port() -> int:
    p = int(os.environ.get("CA_PORT", "").strip() or 8790)
    if not 1024 <= p <= 65535:
        raise SystemExit("CA_PORT must be 1024-65535")
    return p


def pid_file() -> Path:
    return data_dir() / "server.pid"


def prepare_env() -> None:
    os.environ["DATA_DIR"] = str(data_dir())
    os.environ["CA_PACKAGED"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    if str(SERVER) not in sys.path:
        sys.path.insert(0, str(SERVER))
    data_dir().mkdir(parents=True, exist_ok=True)


def health(timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port()}/health", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
            return d if isinstance(d, dict) and "version" in d else None
    except Exception:
        return None


def port_busy() -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((HOST, port())) == 0


# ---- Windows process helpers (ctypes, no extra packages) ----
def _image_path(pid: int) -> str | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = wintypes.DWORD(len(buf))
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return None
        return buf.value
    finally:
        k32.CloseHandle(h)


def _terminate(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x0001 | 0x00100000, False, pid)  # PROCESS_TERMINATE | SYNCHRONIZE
    if not h:
        return False
    try:
        return bool(k32.TerminateProcess(h, 0)) and k32.WaitForSingleObject(h, 10000) == 0
    finally:
        k32.CloseHandle(h)


def same_exe(a: str | None, b: Path) -> bool:
    if not a:
        return False
    if os.path.normcase(os.path.abspath(a)) == os.path.normcase(str(b)):
        return True
    # Setup may use a DOS short path for the same file on a hosted Windows runner.
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def stop() -> int:
    """Stop only the server this install started: the pid must still run THIS install's python.exe."""
    f = pid_file()
    if not f.exists():
        print("not running (no pid file)")
        return 0
    try:
        pid = int(json.loads(f.read_text(encoding="utf-8"))["pid"])
    except Exception:
        f.unlink(missing_ok=True)
        print("stale pid file removed")
        return 0
    img = _image_path(pid)
    if not same_exe(img, PY):
        f.unlink(missing_ok=True)
        print(f"pid {pid} is not this install's server ({img or 'not running'}); pid file removed, nothing killed")
        return 0
    if _terminate(pid):
        f.unlink(missing_ok=True)
        print("stopped")
        return 0
    print(f"could not stop pid {pid}")
    return 1


def _open_when_ready(open_browser: bool) -> None:
    for _ in range(120):
        h = health(1.0)
        if h:
            break
        time.sleep(0.5)
    else:
        print("server did not become ready in 60s")
        return
    url = f"http://{HOST}:{port()}/admin"
    if h.get("setup_required"):
        url = f"http://{HOST}:{port()}/setup"
        code = data_dir() / "setup-code.txt"
        print("\n=== First run: open", url, "and enter the one-time setup code from", code, "===")
        if code.exists():
            print("    setup code:", code.read_text(encoding="utf-8").strip())
    print(f"\nComplaint Agent {h.get('version')} is running at {url}  (close this window to stop)\n")
    if open_browser:
        import webbrowser
        webbrowser.open(url)


def run(open_browser: bool = True) -> int:
    h = health()
    if h:
        print(f"already running (version {h.get('version')})")
        if open_browser:
            import webbrowser
            webbrowser.open(f"http://{HOST}:{port()}/admin")
        return 0
    if port_busy():
        print(f"port {port()} is used by another program. Set CA_PORT to another port and start again.")
        return 2
    prepare_env()
    if os.name == "nt":
        os.system("title Complaint Agent")
    pid_file().write_text(json.dumps({"pid": os.getpid(), "exe": str(PY)}), encoding="utf-8")
    threading.Thread(target=_open_when_ready, args=(open_browser,), daemon=True).start()
    import uvicorn
    try:
        os.chdir(SERVER)
        uvicorn.run("app.main:app", host=HOST, port=port(), log_level="info")
    finally:
        try:
            if json.loads(pid_file().read_text(encoding="utf-8")).get("pid") == os.getpid():
                pid_file().unlink()
        except Exception:
            pass
    return 0


def main(argv: list[str]) -> int:
    if "--stop" in argv:
        if "--data-dir" in argv:
            index = argv.index("--data-dir") + 1
            if index >= len(argv) or not Path(argv[index]).is_absolute():
                print("--data-dir requires an absolute directory path")
                return 2
            os.environ["DATA_DIR"] = argv[index]
        return stop()
    if "--status" in argv:
        h = health()
        print(json.dumps(h) if h else "not running")
        return 0 if h else 1
    if "--setup-cli" in argv:
        prepare_env()
        os.chdir(SERVER)
        from app import setup_cli
        return setup_cli.main()
    try:
        rc = run(open_browser="--no-browser" not in argv)
    except Exception:  # e.g. refusing to open data written by a newer version
        import traceback
        traceback.print_exc()
        rc = 1
    if rc and sys.stdin and sys.stdin.isatty() and "--no-pause" not in argv:
        input("press Enter to close")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
