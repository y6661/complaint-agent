"""从已提交的 Git 内容打下载用的源码包（不打包工作区里的临时文件）。

    python distribution/build.py                 # 用 HEAD，输出到 dist/
    python distribution/build.py --ref v2.2.0 --output dist

产出两个 ZIP，文件名带产品版本（提交号打印在输出里，写进 Release 说明）：
- ComplaintAgent-Source-<版本>.zip：完整服务源码（方案 A；用 start-ab.bat 启动就是 A+B，B 影子运行）。
- ComplaintAgent-Plan-B-Source-<版本>.zip：方案 B 独立版，只有 research/plan_b + LICENSE +
  distribution/plan-b 下的 README.md、run-b.bat，只用 Python 标准库。
每个 ZIP 旁边写一个 .sha256。
文件名、内容、时间和属性都固定；压缩字节取决于 zlib 版本，不同机器的 Python 自带 zlib 不同时校验码仍可能不同。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def files_at(ref: str, prefix: str = "") -> list[str]:
    out = git("ls-tree", "-r", "--name-only", "-z", ref, *([prefix] if prefix else []))
    return [p for p in out.decode("utf-8").split("\0") if p]


def blob(ref: str, path: str) -> bytes:
    data = git("show", f"{ref}:{path}")
    if path.endswith(".bat"):  # 仓库里存 LF，Windows 批处理要 CRLF（.gitattributes 只在检出时转换）
        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return data


def write_zip(target: Path, entries: list[tuple[str, bytes]]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))  # 固定时间，同一提交打出同样的包
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # 固定为 Unix，否则 Windows 上默认是 0，同一提交在两边打出的包校验码不同
            info.external_attr = 0o644 << 16
            z.writestr(info, data, compresslevel=6)
    target.write_bytes(buf.getvalue())
    digest = hashlib.sha256(buf.getvalue()).hexdigest()
    target.with_name(target.name + ".sha256").write_text(f"{digest}  {target.name}\n", encoding="ascii")
    return digest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="打源码下载包")
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--output", default=str(ROOT / "dist"))
    a = ap.parse_args(argv)
    sha = git("rev-parse", "--short=7", a.ref).decode().strip()
    version = re.search(r'^VERSION = "([^"]+)"', blob(a.ref, "server/app/version.py").decode("utf-8"), re.M).group(1)
    out = Path(a.output)
    out.mkdir(parents=True, exist_ok=True)

    full = [(f"complaint-agent/{p}", blob(a.ref, p)) for p in files_at(a.ref)]
    name_full = f"ComplaintAgent-Source-{version}.zip"
    d1 = write_zip(out / name_full, full)

    top = "complaint-agent-plan-b"
    b = [(f"{top}/{p}", blob(a.ref, p)) for p in files_at(a.ref, "research/plan_b")]
    b += [(f"{top}/LICENSE", blob(a.ref, "LICENSE")),
          (f"{top}/README.md", blob(a.ref, "distribution/plan-b/README.md")),
          (f"{top}/run-b.bat", blob(a.ref, "distribution/plan-b/run-b.bat"))]
    name_b = f"ComplaintAgent-Plan-B-Source-{version}.zip"
    d2 = write_zip(out / name_b, b)

    print(f"commit {sha}")
    print(f"{name_full}  {len(full)} files  sha256 {d1}")
    print(f"{name_b}  {len(b)} files  sha256 {d2}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
