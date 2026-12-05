"""V2 Batch 2：导入样本的人工标注工作流（双人初标 + 独立仲裁）。

与案件标注（labels.py）同一套规则，复用 labels._state 判定状态，但单独建表 sample_labels：
导入的历史举报不是本系统的案件，不能混进 labels 表（labels 的一致率、导出、疑难样本都按案件统计）。

- 只有 status=valid 的导入记录可以标注；重复、隔离、被拒的记录不进标注队列。
- 合成来源（data_source=synthetic）的记录只能产生 synthetic 标签；真实来源的记录产生 human_labeled 标签。
- 标注员看不到平台原始结论（source_label），避免锚定；仲裁员也看不到。
- 两位不同标注员一致 → 定稿；不一致 → 只能由第三人仲裁。
"""
from __future__ import annotations

import json

from . import db, labels

SCHEMA = """
CREATE TABLE IF NOT EXISTS sample_labels (
  id INTEGER PRIMARY KEY AUTOINCREMENT, record_id INTEGER NOT NULL,
  label TEXT, scene TEXT DEFAULT '', rule_id TEXT DEFAULT '', data_source TEXT,
  labeler TEXT, round TEXT DEFAULT 'first', note TEXT DEFAULT '', created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sample_labels ON sample_labels(record_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

_PUBLIC = ("id", "source", "data_source", "reported_at", "scene", "reason", "target_type", "reporter_pid", "accused_pid",
           "text", "context", "edits")


def labelable(record_id: int) -> dict | None:
    r = db.one("SELECT * FROM ingest_records WHERE id=? AND status='valid'", (record_id,))
    if not r or not (r["text"] or "").strip():
        return None
    out = {k: r[k] for k in _PUBLIC}
    out["context"] = json.loads(out["context"] or "[]")
    out["edits"] = json.loads(out["edits"] or "[]")
    return out


def _source(rec: dict) -> str:
    return "synthetic" if rec["data_source"] == "synthetic" else "real"


def of_record(record_id: int) -> list[dict]:
    return db.q("SELECT * FROM sample_labels WHERE record_id=? ORDER BY id", (record_id,))


def state(record_id: int) -> dict:
    rec = labelable(record_id)
    return labels._state(of_record(record_id), _source(rec)) if rec else labels._state([], None)


def add(record_id: int, label: str, labeler: str, scene: str = "", rule_id: str = "", note: str = "",
        arbitration: bool = False) -> dict:
    with db.transaction():
        rec = labelable(record_id)
        if not rec:
            raise ValueError("只有有效（未重复、未隔离）的导入样本可以标注")
        if label not in labels.LABELS:
            raise ValueError("标签只能是 violation / no_violation / uncertain")
        if not (labeler or "").strip():
            raise ValueError("标注者不能为空")
        source = _source(rec)
        data_source = "synthetic" if source == "synthetic" else "human_labeled"
        st = labels._state(of_record(record_id), source)
        first = {r["labeler"] for r in st["labels"] if r["round"] == "first"}
        if arbitration:
            if st["status"] != "disputed" or labeler in first:
                raise ValueError("仲裁须由独立审核员处理两位初标员的分歧")
        elif labeler in first or st["status"] not in ("unlabeled", "single"):
            raise ValueError("初标只接受两位不同的标注员；分歧应提交仲裁")
        db.x("""INSERT INTO sample_labels(record_id,label,scene,rule_id,data_source,labeler,round,note,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
             (record_id, label, scene[:40], rule_id[:40], data_source, labeler, "arbitration" if arbitration else "first",
              note[:500], db.now()))
        return labels._state(of_record(record_id), source)


def queue(kind: str = "need_first", limit: int = 50, labeler: str = "") -> list[dict]:
    """need_first 待初标 | need_second 待第二人 | disputed 待仲裁。不返回 source_label。"""
    target = {"need_first": "unlabeled", "need_second": "single", "disputed": "disputed"}.get(kind)
    if not target:
        raise ValueError("队列类型只能是 need_first / need_second / disputed")
    out = []
    for r in db.q("SELECT id FROM ingest_records WHERE status='valid' ORDER BY id LIMIT 5000"):
        rows = of_record(r["id"])
        if target == "unlabeled" and rows:
            continue
        rec = labelable(r["id"])
        st = labels._state(rows, _source(rec))
        if st["status"] == target and not any(x["labeler"] == labeler for x in st["labels"]):
            out.append({**rec, "label_status": st["status"]})
        if len(out) >= limit:
            break
    return out


def finals(data_source: str) -> list[dict]:
    """有最终人工结论的样本（双人一致或仲裁）。data_source：synthetic 或 real。"""
    out = []
    for r in db.q("""SELECT DISTINCT r.id FROM ingest_records r JOIN sample_labels l ON l.record_id=r.id
                     WHERE r.status='valid' AND r.data_source=? ORDER BY r.id""", (data_source,)):
        st = state(r["id"])
        if st["final"]:
            out.append({"record_id": r["id"], "label": st["final"], "label_status": st["status"]})
    return out


def agreement(data_source: str = "") -> dict:
    """双人初标一致率 + Cohen's kappa（只统计两位初标员都完成的样本）。"""
    pairs = []
    sql = """SELECT DISTINCT l.record_id FROM sample_labels l JOIN ingest_records r ON r.id=l.record_id
             WHERE l.round='first' AND r.status='valid'"""
    args: tuple = ()
    if data_source:
        sql, args = sql + " AND r.data_source=?", (data_source,)
    for r in db.q(sql, args):
        st = state(r["record_id"])
        firsts = [x["label"] for x in st["labels"] if x["round"] == "first"]
        if len(firsts) >= 2:
            pairs.append((firsts[0], firsts[1]))
    n = len(pairs)
    if not n:
        return {"double_labeled": 0, "agreement": None, "kappa": None}
    po = sum(a == b for a, b in pairs) / n
    cats = set(labels.LABELS)
    pe = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in cats)
    kappa = None if pe >= 1 else round((po - pe) / (1 - pe), 3)
    return {"double_labeled": n, "agreement": round(po, 3), "kappa": kappa}
