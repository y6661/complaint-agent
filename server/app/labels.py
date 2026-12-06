"""标注与反馈闭环（V0.3 建表 / V0.8 流程）。

- 每条标注都带 data_source：synthetic 合成 | real 线上真实 | human_labeled 人工标注 | model_inferred 模型推断。
  只有 human_labeled（以及人工定案的 real 案件）能进训练集和正式评测；synthetic 只做工程验证；model_inferred 永远不当真值。
- 双人复核：同一案件两名不同标注员给出一致标签 → 定稿；不一致 → 进仲裁，仲裁员（reviewer 以上）给出最终标签。
- 疑难样本挖掘：人工结论与规则/模型/研判不一致、申诉改判、低置信度、近似重复里标签不一致。
- 导出：JSONL，文本经 PII 脱敏，带数据来源和版本。
"""
from __future__ import annotations

import json

from . import db, rules

DATA_SOURCES = ("synthetic", "real", "human_labeled", "model_inferred")
LABELS = ("violation", "no_violation", "uncertain")
EXPORTABLE_STATUSES = ("executed", "dismissed", "upheld")
LABELABLE_STATUSES = (*EXPORTABLE_STATUSES, "revoked", "closed_insufficient")
_STATUS_PARAMS = ",".join("?" for _ in LABELABLE_STATUSES)
_EVIDENCE_FIELDS = {"content": "content", "message": "message"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS labels (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER, sample_id TEXT DEFAULT '',
  label TEXT, scene TEXT DEFAULT '', rule_id TEXT DEFAULT '',
  data_source TEXT DEFAULT 'human_labeled',
  labeler TEXT, round TEXT DEFAULT 'first',   -- first 初标 | arbitration 仲裁
  note TEXT DEFAULT '', created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_labels_case ON labels(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
db.add_columns("cases", {"data_source": "TEXT DEFAULT 'real'"})


def labelable_case(case_id: int) -> dict | None:
    case = db.one("""SELECT id,no,kind,status,scenario,data_source,target_kind,target_id,snapshot,final_rule
                      FROM cases WHERE id=?""", (case_id,))
    if not case or case["kind"] != "report" or case["status"] not in LABELABLE_STATUSES:
        return None
    text = evidence_text(case)
    if not text:
        return None
    case["evidence"] = text
    del case["snapshot"]
    return case


def evidence_text(case: dict) -> str:
    """Return masked text from a valid saved snapshot, or an empty string."""
    from . import vectors
    return vectors.mask_pii(_snapshot_text(case))


def _snapshot_text(case: dict) -> str:
    """Validate the saved target before using any of its evidence."""
    key = _EVIDENCE_FIELDS.get(case["target_kind"])
    target_id = case["target_id"]
    if not key or not isinstance(target_id, str) or not target_id.strip():
        return ""
    snapshot = case.get("snapshot")
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot)
        except (ValueError, RecursionError):
            return ""
    target = snapshot.get(key) if isinstance(snapshot, dict) else None
    if not isinstance(target, dict) or target.get("id") != target_id or not isinstance(target.get("content"), str):
        return ""
    edits = snapshot.get("edits", []) if key == "content" else []
    if not isinstance(edits, list) or any(
        not isinstance(edit, dict) or not isinstance(edit.get("content"), str) for edit in edits
    ):
        return ""
    versions = [edit["content"] for edit in edits] + [target["content"]]
    return "\n".join(dict.fromkeys(text for text in versions if text.strip()))


def add(case_id: int, label: str, labeler: str, scene: str = "", rule_id: str = "", note: str = "",
        arbitration: bool = False, data_source: str = "human_labeled") -> dict:
    with db.transaction():
        case = labelable_case(case_id)
        if not case:
            raise ValueError("仅接受有有效目标快照的已结案帖子、评论或私信举报标注")
        if label not in LABELS:
            raise ValueError("标签只能是 violation / no_violation / uncertain")
        if case["status"] == "closed_insufficient" and label != "uncertain":
            raise ValueError("证据不足结案只能标记为判断不了")
        if not labeler.strip() or data_source not in DATA_SOURCES:
            raise ValueError("标注者或来源不合法")
        if case["data_source"] == "synthetic" and data_source != "model_inferred":
            data_source = "synthetic"
        if data_source == "synthetic" and case["data_source"] != "synthetic":
            raise ValueError("真实案件不能混入合成标签")
        if data_source == "model_inferred" and arbitration:
            raise ValueError("模型推断不能作为仲裁结论")
        st = _state(of_case(case_id), case["data_source"])
        first_names = {r["labeler"] for r in st["labels"] if r["round"] == "first"}
        if arbitration:
            if st["status"] != "disputed" or labeler in first_names:
                raise ValueError("仲裁须由独立审核员处理两位初标员的分歧")
        elif data_source != "model_inferred":
            if labeler in first_names or st["status"] not in ("unlabeled", "single"):
                raise ValueError("初标只接受两位不同的标注员；分歧应提交仲裁")
        db.x("INSERT INTO labels(case_id,label,scene,rule_id,data_source,labeler,round,note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
             (case_id, label, scene, rule_id, data_source, labeler, "arbitration" if arbitration else "first", note, db.now()))
        return _state(of_case(case_id), case["data_source"])


def of_case(case_id: int) -> list[dict]:
    return db.q("SELECT * FROM labels WHERE case_id=? ORDER BY id", (case_id,))


def state(case_id: int) -> dict:
    case = labelable_case(case_id)
    return _state(of_case(case_id), case["data_source"]) if case else _state([], None)


def _state(rows: list[dict], source: str | None) -> dict:
    sources = {"synthetic"} if source == "synthetic" else {"real", "human_labeled"}
    initial = {}
    accepted = []
    for row in rows:
        name = row["labeler"]
        if row["data_source"] not in sources or row["label"] not in LABELS or not name:
            continue
        if row["round"] == "first" and len(initial) < 2 and name not in initial:
            initial[name] = row["label"]
            accepted.append(row)
        elif row["round"] == "arbitration" and len(set(initial.values())) == 2 and name not in initial:
            return {"status": "arbitrated", "final": row["label"], "labels": [*accepted, row]}
    if not initial:
        return {"status": "unlabeled", "final": None, "labels": []}
    if len(initial) == 1:
        return {"status": "single", "final": None, "labels": accepted}
    values = set(initial.values())
    return {"status": "agreed" if len(values) == 1 else "disputed",
            "final": values.pop() if len(values) == 1 else None, "labels": accepted}


def queue(kind: str = "need_second", limit: int = 100, labeler: str = "") -> list[dict]:
    target = {"need_first": "unlabeled", "need_second": "single", "disputed": "disputed"}.get(kind)
    rows = db.q(f"""WITH eligible AS (
                      SELECT id,no,scenario,status,data_source,target_kind,target_id,snapshot
                      FROM cases WHERE kind='report' AND status IN ({_STATUS_PARAMS})
                        AND target_kind IN (?,?)
                      ORDER BY id DESC LIMIT 2000
                  )
                  SELECT c.*, l.id AS label_id, l.label, l.labeler, l.round, l.data_source AS label_source
                  FROM eligible c LEFT JOIN labels l ON l.case_id=c.id ORDER BY c.id DESC, l.id""",
                (*LABELABLE_STATUSES, *_EVIDENCE_FIELDS))
    from itertools import groupby
    out = []
    for _, group in groupby(rows, key=lambda r: r["id"]):
        batch = list(group)
        case = batch[0]
        st = _state([{"label": r["label"], "labeler": r["labeler"], "round": r["round"], "data_source": r["label_source"]}
                     for r in batch if r["label_id"] is not None], case["data_source"])
        if st["status"] == target and not any(x["labeler"] == labeler for x in st["labels"]) and _snapshot_text(case):
            out.append({k: case[k] for k in ("id", "no", "scenario", "status")})
        if len(out) >= limit:
            break
    return out


def agreement() -> dict:
    """标注一致率（双人初标都完成的案件）。"""
    tot = agree = 0
    for r in db.q("SELECT case_id FROM labels WHERE round='first' GROUP BY case_id HAVING COUNT(DISTINCT labeler)>=2"):
        s = state(r["case_id"])
        if s["status"] not in ("agreed", "disputed", "arbitrated"):
            continue
        tot += 1
        agree += s["status"] in ("agreed",) or (s["status"] == "arbitrated" and len({x["label"] for x in s["labels"] if x["round"] == "first"}) == 1)
    return {"double_labeled": tot, "agreement": round(agree / tot, 3) if tot else None}


def system_view(case: dict) -> str | None:
    """系统（规则/研判）当时给出的结论方向。"""
    v = case.get("verdict") or {}
    if v.get("decision") in LABELS:
        return v["decision"]
    if case["status"] == "executed":
        return "violation"
    return None


def hard_examples(limit: int = 200) -> list[dict]:
    """疑难样本：人工最终结论与系统结论不一致 / 申诉改判 / 研判低置信 / 规则影子与结论相反。"""
    out = []
    for r in db.q("""SELECT id FROM cases WHERE kind='report' AND status IN ('executed','dismissed','revoked','upheld')
                     ORDER BY id DESC LIMIT 3000"""):
        if not labelable_case(r["id"]):
            continue
        c = rules.get_case(r["id"])
        why = []
        final = state(c["id"])["final"]
        staff = (c["decided_by"] or "").startswith("staff:")
        human = final or (("violation" if c["status"] in ("executed", "upheld") else "no_violation") if staff else None)
        sysv = system_view(c)
        if human and sysv and human != sysv and sysv != "uncertain":
            why.append(f"系统判 {sysv}，人工判 {human}")
        if c["status"] == "revoked":
            why.append("处罚被撤销（申诉成立或误判）")
        conf = (c.get("verdict") or {}).get("confidence")
        if isinstance(conf, (int, float)) and 0.4 <= conf <= 0.7:
            why.append(f"研判置信度 {conf:.2f} 处于模糊区间")
        if why:
            out.append({"case_id": c["id"], "no": c["no"], "scenario": c["scenario"], "status": c["status"],
                        "human": human, "system": sysv, "why": why})
        if len(out) >= limit:
            break
    return out


def export(include_synthetic: bool = False, platform: str = "") -> list[dict]:
    """训练/评测导出：只导出有最终人工标签的案件（双人一致或仲裁），文本脱敏。"""
    out = []
    for r in db.q("SELECT DISTINCT case_id FROM labels"):
        c = labelable_case(r["case_id"])
        if not c or c["status"] not in EXPORTABLE_STATUSES:
            continue
        cp = (db.one("SELECT platform_id FROM cases WHERE id=?", (c["id"],)) or {}).get("platform_id") or "default"
        if platform and cp != platform:
            continue
        st = _state(of_case(c["id"]), c["data_source"])
        if st["final"] not in ("violation", "no_violation"):
            continue
        src = c.get("data_source")
        if src not in ("real", "human_labeled") and not (src == "synthetic" and include_synthetic):
            continue
        out.append({"case_id": c["id"], "platform_id": cp, "scenario": c["scenario"], "label": st["final"], "label_status": st["status"],
                    "data_source": "human_labeled" if src == "real" else src, "text": c["evidence"],
                    "rule_id": next((x["rule_id"] for x in reversed(st["labels"]) if x["rule_id"] and x["label"] == st["final"]),
                                    c.get("final_rule") or "")})
    return out


def export_jsonl(path: str, **kw) -> int:
    rows = export(**kw)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)
