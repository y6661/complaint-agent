"""标注与反馈闭环（V0.3 建表 / V0.8 流程）。

- 每条标注都带 data_source：synthetic 合成 | real 线上真实 | human_labeled 人工标注 | model_inferred 模型推断。
  只有 human_labeled（以及人工定案的 real 案件）能进训练集和正式评测；synthetic 只做工程验证；model_inferred 永远不当真值。
- 双人复核：同一案件两名不同标注员给出一致标签 → 定稿；不一致 → 进仲裁，仲裁员（reviewer 以上）给出最终标签。
- 疑难样本挖掘：人工结论与规则/模型/研判不一致、申诉改判、低置信度、近似重复里标签不一致。
- 导出：JSONL，文本经 PII 脱敏，带数据来源和版本。
"""
from __future__ import annotations

import json

from . import db

DATA_SOURCES = ("synthetic", "real", "human_labeled", "model_inferred")
LABELS = ("violation", "no_violation", "uncertain")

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


def add(case_id: int, label: str, labeler: str, scene: str = "", rule_id: str = "", note: str = "",
        arbitration: bool = False, data_source: str = "human_labeled") -> dict:
    if label not in LABELS:
        raise ValueError("标签只能是 violation / no_violation / uncertain")
    if data_source not in DATA_SOURCES:
        raise ValueError("data_source 不合法")
    if data_source == "model_inferred" and arbitration:
        raise ValueError("模型推断不能作为仲裁结论")
    if not arbitration and db.one("SELECT id FROM labels WHERE case_id=? AND labeler=? AND round='first'", (case_id, labeler)):
        raise ValueError("同一标注员对同一案件只能初标一次（双人复核需要两个人）")
    # V1.1 防仲裁绕过：校验放在数据层，任何入口（接口、脚本）都绕不过去
    st = state(case_id)
    if arbitration:
        if st["status"] != "disputed":
            raise ValueError(f"只有两名标注员意见不一致的案件才能仲裁（当前：{st['status']}）")
        if any(r["labeler"] == labeler and r["round"] == "first" for r in st["labels"]):
            raise ValueError("参与过初标的人不能仲裁同一案件")
    elif st["status"] == "arbitrated":
        raise ValueError("案件已仲裁定稿，不能再追加初标")
    db.x("INSERT INTO labels(case_id,label,scene,rule_id,data_source,labeler,round,note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (case_id, label, scene, rule_id, data_source, labeler, "arbitration" if arbitration else "first", note, db.now()))
    return state(case_id)


def of_case(case_id: int) -> list[dict]:
    return db.q("SELECT * FROM labels WHERE case_id=? ORDER BY id", (case_id,))


def state(case_id: int) -> dict:
    """返回 {status: unlabeled|single|agreed|disputed|arbitrated, final: 标签或 None}"""
    rows = [r for r in of_case(case_id) if r["data_source"] != "model_inferred"]
    arb = [r for r in rows if r["round"] == "arbitration"]
    if arb:
        return {"status": "arbitrated", "final": arb[-1]["label"], "labels": rows}
    first = {}
    for r in rows:
        first[r["labeler"]] = r["label"]
    if not first:
        return {"status": "unlabeled", "final": None, "labels": rows}
    if len(first) == 1:
        return {"status": "single", "final": None, "labels": rows}
    vals = set(first.values())
    return {"status": "agreed" if len(vals) == 1 else "disputed", "final": vals.pop() if len(vals) == 1 else None, "labels": rows}


def queue(kind: str = "need_second", limit: int = 100) -> list[dict]:
    """标注队列：need_first 没人标过的已结案案件；need_second 只有一人标；disputed 待仲裁。"""
    rows = db.q("""SELECT c.id, c.no, c.scenario, c.status, c.decided_by,
                   (SELECT COUNT(DISTINCT labeler) FROM labels l WHERE l.case_id=c.id AND l.round='first') AS n_first,
                   (SELECT COUNT(*) FROM labels l WHERE l.case_id=c.id AND l.round='arbitration') AS n_arb
                   FROM cases c WHERE c.kind='report' AND c.status IN ('executed','dismissed','revoked','upheld','closed_insufficient')
                   ORDER BY c.id DESC LIMIT 2000""")
    out = []
    for r in rows:
        if kind == "need_first" and r["n_first"] == 0:
            out.append(r)
        elif kind == "need_second" and r["n_first"] == 1 and not r["n_arb"]:
            out.append(r)
        elif kind == "disputed" and r["n_first"] >= 2 and not r["n_arb"] and state(r["id"])["status"] == "disputed":
            out.append(r)
        if len(out) >= limit:
            break
    return out


def agreement() -> dict:
    """标注一致率（双人初标都完成的案件）。"""
    tot = agree = 0
    for r in db.q("SELECT case_id FROM labels WHERE round='first' GROUP BY case_id HAVING COUNT(DISTINCT labeler)>=2"):
        s = state(r["case_id"])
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
    from . import rules
    out = []
    for r in db.q("""SELECT id FROM cases WHERE kind='report' AND status IN ('executed','dismissed','revoked','upheld')
                     ORDER BY id DESC LIMIT 3000"""):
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


def export(include_synthetic: bool = False) -> list[dict]:
    """训练/评测导出：只导出有最终人工标签的案件（双人一致或仲裁），文本脱敏。"""
    from . import rules, vectors
    out = []
    for r in db.q("SELECT DISTINCT case_id FROM labels"):
        st = state(r["case_id"])
        if not st["final"]:
            continue
        c = rules.get_case(r["case_id"])
        if not c:
            continue
        src = c.get("data_source") or "real"
        if src == "synthetic" and not include_synthetic:
            continue
        text = "\n".join(rules._content_texts(c))
        out.append({"case_id": c["id"], "scenario": c["scenario"], "label": st["final"], "label_status": st["status"],
                    "data_source": "human_labeled" if src == "real" else src, "text": vectors.mask_pii(text),
                    "rule_id": next((x["rule_id"] for x in reversed(st["labels"]) if x["rule_id"]), c.get("final_rule") or "")})
    return out


def export_jsonl(path: str, **kw) -> int:
    rows = export(**kw)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)
