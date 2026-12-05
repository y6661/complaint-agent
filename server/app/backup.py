"""数据库备份（V0.9）：SQLite 在线备份 API，写到 data/backups/，保留最近 N 份（BACKUP_KEEP，默认 14）。

命令行：.venv\\Scripts\\python -m app.backup
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

from . import config, db


def run() -> Path:
    d = config.DATA_DIR / "backups"
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"complaint-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    dst = sqlite3.connect(out)
    with db._lock:
        db._db.backup(dst)
    dst.close()
    keep = int(config.env("BACKUP_KEEP", "14") or 14)
    for old in sorted(d.glob("complaint-*.db"))[:-keep]:
        old.unlink()
    return out


if __name__ == "__main__":
    print(run())
