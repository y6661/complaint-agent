"""V2 No.016：容灾备份、校验与恢复演练。

全量备份（data/backups/full-<时间>/）包含：
- 数据库（SQLite 在线备份）：案件、审计日志、生命周期对象（规则 / Prompt / 工作流 / 融合矩阵 / 处罚矩阵 / 模型版本记录）、
  向量知识库原文与版本（vec_items）、标注、数据集、评测、实验、风险事件；
- 规则配置（data/rules.json 与 rules.default.json）、模型文件（data/models/）、知识库原文（knowledge/）、
  导入的原始文件和上传文件（data/imports/、data/uploads/，存在时）。
- 不包含密钥（secret.key、脱敏密钥、.env）：密钥要单独保管，清单里只列出需要另外恢复的文件名。
每个文件记录 SHA-256，verify() 重新计算核对；drill() 把备份复制到临时目录打开、做完整性检查、核对行数，
记录实际恢复耗时（RTO 实测）和最近一次备份距今的时间（RPO 实测）。演练不碰线上数据库。
RPO / RTO 目标在 rules.json 的 dr_targets（rpo_hours / rto_minutes）里配置，系统不预设，需要你决定。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from . import config, db

SCHEMA = """
CREATE TABLE IF NOT EXISTS dr_drills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, backup TEXT, ok INTEGER, seconds REAL, detail TEXT, actor TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

ROOT = config.DATA_DIR / "backups"
SECRETS = ("secret.key", "pseudonym.key", ".env")
KEY_TABLES = ("cases", "audit", "gov_objects", "change_log", "vec_items", "labels", "datasets", "executions", "risk_events")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts(conn: sqlite3.Connection) -> dict:
    out = {}
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in KEY_TABLES:
        if t in have:
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    return out


def backup_all(actor: str) -> dict:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base = ROOT / f"full-{ts}"
    n = 1
    while base.exists():
        n += 1
        base = ROOT / f"full-{ts}-{n}"
    base.mkdir(parents=True)
    t0 = time.time()
    dst = sqlite3.connect(base / "complaint.db")
    with db._lock:
        db._db.backup(dst)
    counts = _counts(dst)
    dst.close()
    from . import rules
    for src, name in ((rules.RULES_FILE, "config/rules.json"), (rules.DEFAULT_FILE, "config/rules.default.json")):
        if src.exists():
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, base / name)
    for src, name in ((config.DATA_DIR / "models", "models"), (config.KNOWLEDGE_DIR, "knowledge"),
                      (config.DATA_DIR / "imports", "imports"), (config.DATA_DIR / "uploads", "uploads")):
        if src.exists():
            shutil.copytree(src, base / name, ignore=shutil.ignore_patterns(*SECRETS))
    files = {str(p.relative_to(base)).replace("\\", "/"): {"sha256": _sha(p), "size": p.stat().st_size}
             for p in sorted(base.rglob("*")) if p.is_file()}
    manifest = {"name": base.name, "created_at": db.now(), "created_by": actor, "app_env": config.APP_ENV, "files": files,
                "row_counts": counts, "seconds": round(time.time() - t0, 3),
                "not_included": [s for s in SECRETS if (config.DATA_DIR / s).exists() or s == ".env"],
                "note": "密钥不在备份里，需要单独保管和恢复"}
    (base / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    from . import rules as r_
    r_.audit(0, actor, "全量备份", {"name": base.name, "files": len(files), "row_counts": counts})
    keep = int(config.env("DR_KEEP", "14") or 14)
    for old in sorted(p for p in ROOT.glob("full-*") if p.is_dir())[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    return manifest


def _dir(name: str) -> Path:
    p = (ROOT / name).resolve()
    if ROOT.resolve() not in p.parents or not p.name.startswith("full-") or not (p / "manifest.json").exists():
        raise ValueError("备份不存在")
    return p


def listing() -> list[dict]:
    out = []
    for p in sorted((x for x in ROOT.glob("full-*") if x.is_dir()), reverse=True) if ROOT.exists() else []:
        try:
            m = json.loads((p / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({"name": p.name, "created_at": m["created_at"], "files": len(m["files"]), "row_counts": m["row_counts"],
                    "bytes": sum(f["size"] for f in m["files"].values())})
    return out


def verify(name: str) -> dict:
    base = _dir(name)
    m = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    bad = [f for f, info in m["files"].items() if not (base / f).exists() or _sha(base / f) != info["sha256"]]
    return {"name": name, "ok": not bad, "checked": len(m["files"]), "mismatched": bad}


def drill(name: str, actor: str) -> dict:
    """恢复演练：复制到临时目录 → 打开数据库 → 完整性检查 → 核对行数和配置。不覆盖线上数据。"""
    t0 = time.time()
    v = verify(name)
    base = _dir(name)
    m = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    detail: dict = {"hash_ok": v["ok"], "mismatched": v["mismatched"]}
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "restore"
        shutil.copytree(base, target)
        conn = sqlite3.connect(target / "complaint.db")
        try:
            detail["integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
            counts = _counts(conn)
            detail["row_counts_ok"] = counts == m["row_counts"]
            detail["governance_objects"] = conn.execute("SELECT COUNT(*) FROM gov_objects").fetchone()[0] \
                if "gov_objects" in counts else 0
        finally:
            conn.close()
        cfg = target / "config" / "rules.json"
        detail["rules_json_ok"] = (not cfg.exists()) or bool(json.loads(cfg.read_text(encoding="utf-8")).get("rules"))
    ok = v["ok"] and detail["integrity"] == "ok" and detail["row_counts_ok"] and detail["rules_json_ok"]
    secs = round(time.time() - t0, 3)
    db.x("INSERT INTO dr_drills(backup,ok,seconds,detail,actor,created_at) VALUES(?,?,?,?,?,?)",
         (name, int(ok), secs, json.dumps(detail, ensure_ascii=False), actor, db.now()))
    from . import rules
    rules.audit(0, actor, "恢复演练", {"backup": name, "ok": ok, "seconds": secs})
    return {"backup": name, "ok": ok, "seconds": secs, **detail}


def status() -> dict:
    from . import rules
    t = rules.load_cfg().get("dr_targets") or {}
    bs = listing()
    age = None
    if bs:
        age = round((dt.datetime.now() - dt.datetime.strptime(bs[0]["created_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600, 2)
    last = db.one("SELECT * FROM dr_drills ORDER BY id DESC LIMIT 1")
    if last:
        last["detail"] = json.loads(last["detail"] or "{}")
    rto_min = round(last["seconds"] / 60, 3) if last else None
    return {"backups": bs, "latest_age_hours": age, "last_drill": last,
            "targets": {"rpo_hours": t.get("rpo_hours"), "rto_minutes": t.get("rto_minutes"),
                        "note": "" if t else "RPO / RTO 目标没有设定，需要你决定（rules.json 的 dr_targets）"},
            "meets": {"rpo": (age is not None and age <= t["rpo_hours"]) if t.get("rpo_hours") else None,
                      "rto": (rto_min is not None and rto_min <= t["rto_minutes"]) if t.get("rto_minutes") else None},
            "measured": {"rpo_hours": age, "rto_minutes": rto_min},
            "drills": db.q("SELECT id, backup, ok, seconds, actor, created_at FROM dr_drills ORDER BY id DESC LIMIT 20")}


if __name__ == "__main__":
    print(json.dumps(backup_all("system:cli"), ensure_ascii=False, indent=2)[:2000])
