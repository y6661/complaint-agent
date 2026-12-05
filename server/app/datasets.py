"""V2 Batch 2：训练 / 评测数据集管理（版本、冻结、哈希、划分）。

- 数据集只从「有最终人工结论」的导入样本生成（双人一致或仲裁），uncertain 不进训练/评测，只计数。
- 每次生成都是新版本（同名 version+1），草稿可以冻结；冻结后条目不可修改，只能生成新版本。删除不提供。
- 冻结时对规范化 JSONL 内容计算 SHA-256；verify() 随时重算核对，模型元数据里记录的就是这个哈希。
- 来源不混：real 来源生成 verified_real 数据集，synthetic 来源生成 synthetic 数据集（只能做工程验证）。
- 划分（固定盐，跨版本稳定，同一文本永远在同一边）：
  1. 时间外推：按举报时间取最后 oot_ratio 的时间点作为切点，最早一条都晚于切点的文本组整体进 oot（out-of-time 测试集）；
  2. 其余文本组按标准化文本哈希分 holdout / train；
  3. 这些组里晚于切点的条目标记 excluded（否则训练集会看到「未来」数据）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import config, db, sample_labels
from . import textnorm as tn

SPLIT_SALT = "v2-batch2-split"
SPLITS = ("train", "holdout", "oot", "excluded")

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, version INTEGER, status TEXT DEFAULT 'draft',
  source TEXT, sha256 TEXT DEFAULT '', created_by TEXT, created_at TEXT, frozen_by TEXT DEFAULT '', frozen_at TEXT DEFAULT '',
  params TEXT DEFAULT '{}', stats TEXT DEFAULT '{}', UNIQUE(name, version)
);
CREATE TABLE IF NOT EXISTS dataset_items (
  dataset_id INTEGER, record_id INTEGER, label TEXT, label_status TEXT, scene TEXT, split TEXT, text_hash TEXT,
  reported_at TEXT, PRIMARY KEY(dataset_id, record_id)
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


def group_key(text: str) -> str:
    return hashlib.sha1(tn.squash(text or "").encode()).hexdigest()


def _bucket(key: str, ratio: float) -> bool:
    return int(hashlib.sha1((SPLIT_SALT + "|" + key).encode()).hexdigest(), 16) % 1000 < ratio * 1000


def assign_splits(rows: list[dict], oot_ratio: float = 0.2, holdout_ratio: float = 0.2) -> tuple[dict[int, str], str]:
    """rows: [{record_id, text, reported_at}] → ({record_id: split}, cutoff)。"""
    times = sorted(r["reported_at"] for r in rows)
    cutoff = times[min(len(times) - 1, int(len(times) * (1 - oot_ratio)))] if times and oot_ratio > 0 else "9999"
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(group_key(r["text"]), []).append(r)
    out = {}
    for key, members in groups.items():
        if min(m["reported_at"] for m in members) >= cutoff:
            for m in members:
                out[m["record_id"]] = "oot"
            continue
        split = "holdout" if _bucket(key, holdout_ratio) else "train"
        for m in members:
            out[m["record_id"]] = "excluded" if m["reported_at"] >= cutoff else split
    return out, cutoff


def create(name: str, data_source: str, actor: str, scenes: list[str] | None = None,
           oot_ratio: float = 0.2, holdout_ratio: float = 0.2) -> dict:
    name = (name or "").strip()
    if not name or len(name) > 60 or not all(c.isalnum() or c in "-_" for c in name):
        raise ValueError("数据集名只能用字母、数字、- 和 _，不超过 60 个字符")
    if data_source not in ("real", "synthetic"):
        raise ValueError("数据来源只能是 real 或 synthetic，不能混用")
    if not (0 <= oot_ratio < 0.9 and 0 <= holdout_ratio < 0.9):
        raise ValueError("划分比例不合法")
    finals = sample_labels.finals(data_source)
    recs = {r["id"]: r for r in db.q(f"""SELECT id,text,scene,reported_at FROM ingest_records
                                        WHERE id IN ({','.join(str(int(f['record_id'])) for f in finals) or '0'})""")}
    rows, skipped = [], {"uncertain": 0, "scene_filtered": 0}
    for f in finals:
        r = recs[f["record_id"]]
        if f["label"] == "uncertain":
            skipped["uncertain"] += 1
            continue
        if scenes and r["scene"] not in scenes:
            skipped["scene_filtered"] += 1
            continue
        rows.append({"record_id": r["id"], "text": r["text"], "scene": r["scene"], "reported_at": r["reported_at"],
                     "label": f["label"], "label_status": f["label_status"]})
    if not rows:
        raise ValueError("没有可用样本：需要先完成双人标注（或仲裁），且结论不是「判断不了」")
    splits, cutoff = assign_splits(rows, oot_ratio, holdout_ratio)
    with db.transaction():
        ver = (db.one("SELECT MAX(version) v FROM datasets WHERE name=?", (name,))["v"] or 0) + 1
        source = "verified_real" if data_source == "real" else "synthetic"
        params = {"data_source": data_source, "scenes": scenes or [], "oot_ratio": oot_ratio, "holdout_ratio": holdout_ratio,
                  "split_salt": SPLIT_SALT, "oot_cutoff": cutoff}
        did = db.x("INSERT INTO datasets(name,version,status,source,created_by,created_at,params) VALUES(?,?,?,?,?,?,?)",
                   (name, ver, "draft", source, actor, db.now(), json.dumps(params, ensure_ascii=False)))
        for r in rows:
            db.x("INSERT INTO dataset_items VALUES(?,?,?,?,?,?,?,?)",
                 (did, r["record_id"], r["label"], r["label_status"], r["scene"], splits[r["record_id"]],
                  group_key(r["text"]), r["reported_at"]))
        stats = _stats(did)
        stats["skipped"] = skipped
        db.x("UPDATE datasets SET stats=? WHERE id=?", (json.dumps(stats, ensure_ascii=False), did))
    return get(did)


def _stats(did: int) -> dict:
    out: dict = {"total": 0, "splits": {}}
    for r in db.q("SELECT split, label, COUNT(*) n FROM dataset_items WHERE dataset_id=? GROUP BY split, label", (did,)):
        out["total"] += r["n"]
        out["splits"].setdefault(r["split"], {})[r["label"]] = r["n"]
    return out


def items(did: int, split: str = "") -> list[dict]:
    sql = """SELECT i.*, r.text, r.data_source, r.external_ref FROM dataset_items i JOIN ingest_records r ON r.id=i.record_id
             WHERE i.dataset_id=?"""
    args: tuple = (did,)
    if split:
        sql, args = sql + " AND i.split=?", (did, split)
    return db.q(sql + " ORDER BY i.record_id", args)


def canonical(did: int) -> bytes:
    lines = [json.dumps({k: r[k] for k in ("record_id", "external_ref", "data_source", "text", "label", "label_status", "scene",
                                            "split", "reported_at")}, ensure_ascii=False, sort_keys=True)
             for r in items(did)]
    return ("\n".join(lines) + "\n").encode("utf-8")


def get(did: int) -> dict | None:
    d = db.one("SELECT * FROM datasets WHERE id=?", (did,))
    if d:
        d["params"], d["stats"] = json.loads(d["params"] or "{}"), json.loads(d["stats"] or "{}")
    return d


def listing() -> list[dict]:
    rows = db.q("SELECT * FROM datasets ORDER BY id DESC")
    for d in rows:
        d["params"], d["stats"] = json.loads(d["params"] or "{}"), json.loads(d["stats"] or "{}")
    return rows


def freeze(did: int, actor: str) -> dict:
    with db.transaction():
        d = get(did)
        if not d:
            raise ValueError("数据集不存在")
        if d["status"] == "frozen":
            raise ValueError("数据集已冻结，不能重复冻结；要改动请生成新版本")
        sha = hashlib.sha256(canonical(did)).hexdigest()
        db.x("UPDATE datasets SET status='frozen', sha256=?, frozen_by=?, frozen_at=? WHERE id=? AND status='draft'",
             (sha, actor, db.now(), did))
    return get(did)


def verify(did: int) -> dict:
    d = get(did)
    if not d or d["status"] != "frozen":
        return {"ok": False, "reason": "未冻结"}
    sha = hashlib.sha256(canonical(did)).hexdigest()
    return {"ok": sha == d["sha256"], "sha256": sha, "expected": d["sha256"]}


def export(did: int, out_dir: str | Path | None = None) -> dict:
    """导出冻结数据集（JSONL + manifest.json）到 data/datasets/<名>-v<版本>/。内容已脱敏，仍不要提交到仓库。"""
    d = get(did)
    if not d or d["status"] != "frozen":
        raise ValueError("只能导出已冻结的数据集")
    v = verify(did)
    if not v["ok"]:
        raise ValueError("数据集内容与冻结哈希不一致，拒绝导出")
    base = Path(out_dir) if out_dir else config.DATA_DIR / "datasets" / f"{d['name']}-v{d['version']}"
    base.mkdir(parents=True, exist_ok=True)
    (base / "data.jsonl").write_bytes(canonical(did))
    manifest = {"name": d["name"], "version": d["version"], "source": d["source"], "sha256": d["sha256"],
                "params": d["params"], "stats": d["stats"], "frozen_at": d["frozen_at"], "frozen_by": d["frozen_by"]}
    (base / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"dir": str(base), **manifest}
