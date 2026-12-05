"""V2 No.016：容灾备份、校验与恢复演练。

全量备份（data/backups/full-<时间>/）包含：
- 数据库（SQLite 在线备份）：案件、审计日志、生命周期对象（规则 / Prompt / 工作流 / 融合矩阵 / 处罚矩阵 / 模型版本记录）、
  向量知识库原文与版本（vec_items）、标注、数据集、评测、实验、风险事件；
- 规则配置（data/rules.json 与 rules.default.json）、模型文件（data/models/）、知识库原文（knowledge/）、
  导入的原始文件和上传文件（data/imports/、data/uploads/，存在时）。
- 不包含密钥（secret.key、脱敏密钥、.env）：密钥要单独保管，清单里只列出需要另外恢复的文件名。
每个文件记录 SHA-256，verify() 重新计算核对；drill() 把备份复制到临时目录打开、做完整性检查、核对行数，
记录实际恢复耗时（RTO 实测）和最近一次备份距今的时间（RPO 实测）。演练不碰线上数据库。
RPO / RTO 目标（Aris 2026-12-06 决策 4）：RPO ≤ 1 小时、RTO ≤ 120 分钟，管理员可在运维参数 dr_targets 里调整。
定时备份（dr_schedule，默认关闭）由 scheduler.py 的后台线程执行；异地加密备份（dr_offsite，默认关闭）把备份打包、
加密后写到另一个目录（另一块盘 / 另一台机器的共享目录 / 网盘挂载目录），写完立即解密核对哈希。
加密用可选依赖 cryptography（Fernet）；没装、没配密钥、没配目录时如实显示「不可用 / 未配置」，绝不写未加密的异地副本。
没有备份、没有演练、没有定时任务时，status() 如实显示「未达标 / 未配置」，不估算、不伪造。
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
CREATE TABLE IF NOT EXISTS dr_offsite_copies (
  id INTEGER PRIMARY KEY AUTOINCREMENT, backup TEXT, path TEXT, sha256 TEXT, bytes INTEGER, ok INTEGER, detail TEXT,
  actor TEXT, created_at TEXT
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


def _restore_checks(target: Path, m: dict) -> dict:
    detail: dict = {}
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
    return detail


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
        detail.update(_restore_checks(target, m))
    ok = v["ok"] and detail["integrity"] == "ok" and detail["row_counts_ok"] and detail["rules_json_ok"]
    secs = round(time.time() - t0, 3)
    db.x("INSERT INTO dr_drills(backup,ok,seconds,detail,actor,created_at) VALUES(?,?,?,?,?,?)",
         (name, int(ok), secs, json.dumps(detail, ensure_ascii=False), actor, db.now()))
    from . import rules
    rules.audit(0, actor, "恢复演练", {"backup": name, "ok": ok, "seconds": secs})
    return {"backup": name, "ok": ok, "seconds": secs, **detail}


# ---------------- 异地加密备份 ----------------
def _cipher(key_env: str):
    """返回 Fernet 加密器；缺依赖或缺密钥时抛 RuntimeError（调用方如实显示，不降级成明文）。"""
    try:
        from cryptography.fernet import Fernet  # 可选依赖，见 DEPENDENCIES.md
    except ImportError:
        raise RuntimeError("不可用：没有安装可选依赖 cryptography，不能加密，所以不写异地副本")
    raw = config.env(key_env, "")
    if not raw:
        raise RuntimeError(f"未配置：环境变量 {key_env} 没有设置加密密钥")
    import base64
    try:
        return Fernet(raw.encode())
    except (ValueError, TypeError):
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()))


def offsite_state() -> dict:
    from . import opsconfig
    o = opsconfig.get("dr_offsite")
    st = {"enabled": o["enabled"], "target_dir": o["target_dir"], "key_env": o["key_env"], "ready": False}
    if not o["enabled"]:
        st["status"] = "未启用"
        return st
    if not o["target_dir"] or not Path(o["target_dir"]).is_absolute():
        st["status"] = "未配置：没有填写异地目录"
        return st
    if not Path(o["target_dir"]).exists():
        st["status"] = "未配置：异地目录不存在或没有挂载"
        return st
    try:
        _cipher(o["key_env"])
    except RuntimeError as e:
        st["status"] = str(e)
        return st
    st["ready"], st["status"] = True, "已配置（系统无法判断目录是否真在异地，请确认是另一台机器或网盘挂载）"
    return st


def offsite_copy(name: str, actor: str) -> dict:
    import io
    import zipfile
    from . import opsconfig, rules
    base = _dir(name)
    st = offsite_state()
    if not st["ready"]:
        raise ValueError(f"异地加密备份{st['status']}")
    o = opsconfig.get("dr_offsite")
    f = _cipher(o["key_env"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(base.rglob("*")):
            if p.is_file():
                z.write(p, str(p.relative_to(base)).replace("\\", "/"))
    plain = buf.getvalue()
    digest = hashlib.sha256(plain).hexdigest()
    token = f.encrypt(plain)
    out = Path(o["target_dir"]) / f"{name}.zip.enc"
    tmp = out.with_suffix(".tmp")
    tmp.write_bytes(token)
    tmp.replace(out)
    ok = hashlib.sha256(f.decrypt(out.read_bytes())).hexdigest() == digest
    (Path(o["target_dir"]) / f"{name}.sha256").write_text(digest + "\n", encoding="utf-8")
    detail = {"plain_bytes": len(plain), "encrypted": True, "verified_decrypt": ok}
    db.x("INSERT INTO dr_offsite_copies(backup,path,sha256,bytes,ok,detail,actor,created_at) VALUES(?,?,?,?,?,?,?,?)",
         (name, str(out), digest, len(token), int(ok), json.dumps(detail, ensure_ascii=False), actor, db.now()))
    rules.audit(0, actor, "异地加密备份", {"backup": name, "ok": ok, "bytes": len(token)})
    if not ok:
        raise ValueError("异地副本解密核对不一致，请检查目标目录")
    return {"backup": name, "path": str(out), "sha256": digest, "bytes": len(token), **detail}


def offsite_verify(name: str) -> dict:
    """完整性校验：解密异地副本，核对打包时记录的 SHA-256。"""
    from . import opsconfig
    st = offsite_state()
    if not st["ready"]:
        raise ValueError(f"异地加密备份{st['status']}")
    o = opsconfig.get("dr_offsite")
    p = Path(o["target_dir"]) / f"{name}.zip.enc"
    rec = db.one("SELECT sha256 FROM dr_offsite_copies WHERE backup=? ORDER BY id DESC LIMIT 1", (name,))
    if not p.exists() or not rec:
        raise ValueError("没有这份异地副本")
    try:
        ok = hashlib.sha256(_cipher(o["key_env"]).decrypt(p.read_bytes())).hexdigest() == rec["sha256"]
    except Exception:  # noqa: BLE001 — Fernet 对被篡改的密文抛 InvalidToken
        ok = False
    return {"backup": name, "ok": ok}


def offsite_drill(name: str, actor: str) -> dict:
    """从异地加密副本恢复演练：解密 → 核对打包哈希 → 解压到临时目录 → 逐文件核对清单哈希 → 打开数据库做完整性检查、核对行数。
    不碰线上数据。结果记入 dr_drills（备份名前缀 offsite:）。"""
    import io
    import zipfile
    from . import opsconfig, rules
    st = offsite_state()
    if not st["ready"]:
        raise ValueError(f"异地加密备份{st['status']}")
    o = opsconfig.get("dr_offsite")
    p = Path(o["target_dir"]) / f"{name}.zip.enc"
    rec = db.one("SELECT sha256 FROM dr_offsite_copies WHERE backup=? ORDER BY id DESC LIMIT 1", (name,))
    if not p.exists() or not rec:
        raise ValueError("没有这份异地副本")
    t0 = time.time()
    detail: dict = {}
    try:
        plain = _cipher(o["key_env"]).decrypt(p.read_bytes())
        detail["decrypt_ok"] = True
    except Exception as e:  # noqa: BLE001 — 密钥不对或密文被改都会到这里
        plain, detail["decrypt_ok"], detail["error"] = b"", False, type(e).__name__
    detail["package_hash_ok"] = bool(plain) and hashlib.sha256(plain).hexdigest() == rec["sha256"]
    ok = detail["decrypt_ok"] and detail["package_hash_ok"]
    if ok:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "restore"
            with zipfile.ZipFile(io.BytesIO(plain)) as z:
                for n in z.namelist():
                    if n.startswith(("/", "\\")) or ".." in Path(n).parts or ":" in n:
                        raise ValueError("异地副本里有非法路径")
                z.extractall(target)
            m = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
            bad = [f for f, info in m["files"].items() if not (target / f).exists() or _sha(target / f) != info["sha256"]]
            detail["files_ok"], detail["mismatched"] = not bad, bad
            detail.update(_restore_checks(target, m))
        ok = detail["files_ok"] and detail["integrity"] == "ok" and detail["row_counts_ok"] and detail["rules_json_ok"]
    secs = round(time.time() - t0, 3)
    db.x("INSERT INTO dr_drills(backup,ok,seconds,detail,actor,created_at) VALUES(?,?,?,?,?,?)",
         (f"offsite:{name}", int(ok), secs, json.dumps(detail, ensure_ascii=False), actor, db.now()))
    rules.audit(0, actor, "异地副本恢复演练", {"backup": name, "ok": ok, "seconds": secs})
    return {"backup": name, "ok": ok, "seconds": secs, **detail}


def _age_hours(ts: str | None):
    if not ts:
        return None
    return round((dt.datetime.now() - dt.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600, 2)


def status() -> dict:
    from . import opsconfig
    t = opsconfig.get("dr_targets")
    sch = opsconfig.get("dr_schedule")
    bs = listing()
    age = _age_hours(bs[0]["created_at"]) if bs else None
    last = db.one("SELECT * FROM dr_drills ORDER BY id DESC LIMIT 1")
    if last:
        last["detail"] = json.loads(last["detail"] or "{}")
    rto_min = round(last["seconds"] / 60, 3) if last and last["ok"] else None
    run = db.one("SELECT * FROM scheduler_runs WHERE task='dr_backup' ORDER BY id DESC LIMIT 1") \
        if db.one("SELECT 1 FROM sqlite_master WHERE name='scheduler_runs'") else None
    off = offsite_state()
    last_off = db.one("SELECT backup, ok, bytes, created_at FROM dr_offsite_copies ORDER BY id DESC LIMIT 1")
    meets = {"rpo": age is not None and age <= t["rpo_hours"], "rto": rto_min is not None and rto_min <= t["rto_minutes"],
             "schedule": bool(sch["enabled"]), "offsite": bool(off["ready"] and last_off and last_off["ok"])}
    gaps = []
    if age is None:
        gaps.append("没有任何备份，RPO 未达标")
    elif not meets["rpo"]:
        gaps.append(f"最近一次备份在 {age} 小时前，超过 RPO {t['rpo_hours']} 小时")
    if rto_min is None:
        gaps.append("没有成功的恢复演练，RTO 无实测值，未达标")
    elif not meets["rto"]:
        gaps.append(f"最近一次演练恢复用了 {rto_min} 分钟，超过 RTO {t['rto_minutes']} 分钟")
    if not sch["enabled"]:
        gaps.append("定时备份未启用：RPO 无法持续保证")
    if not meets["offsite"]:
        gaps.append("异地加密备份" + off["status"] if not off["ready"] else "异地加密备份还没有成功的副本")
    return {"backups": bs, "latest_age_hours": age, "last_drill": last,
            "targets": {"rpo_hours": t["rpo_hours"], "rto_minutes": t["rto_minutes"], "source": "运维参数 dr_targets（管理员可调整）"},
            "meets": meets, "compliant": all(meets.values()), "gaps": gaps,
            "measured": {"rpo_hours": age, "rto_minutes": rto_min},
            "schedule": {**sch, "status": "已启用" if sch["enabled"] else "未启用", "last_run": run},
            "offsite": {**off, "last_copy": last_off},
            "drills": db.q("SELECT id, backup, ok, seconds, actor, created_at FROM dr_drills ORDER BY id DESC LIMIT 20")}


if __name__ == "__main__":
    print(json.dumps(backup_all("system:cli"), ensure_ascii=False, indent=2)[:2000])
