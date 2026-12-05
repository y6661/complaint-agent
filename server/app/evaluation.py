"""V2 Batch 2：模型评测体系（同一冻结数据集对照评测 + 时间外推测试）。

流程：在冻结数据集的 train 上训练 → holdout 上校准并选阈值（满足最低精确率） → oot（时间外推）上出最终数字。
- 只接受已冻结且哈希核对通过的数据集；评测记录带数据集哈希，对照比较必须是同一哈希（约束 6：同数据集对照评测）。
- 门槛（gates）全部通过、且数据集来源是 verified_real，passed 才为 true。合成数据集永远 passed=false，只做工程验证。
- 评测只产出记录，不改任何模型状态；模型能否生效仍由 ml._eligible（清单哈希须人工加入 MODEL_APPROVED_MANIFESTS）把关。
- 纯 Python 内容模型（content_lr）是回滚基线，每次候选评测都应该带上它的同数据集结果做对照。
"""
from __future__ import annotations

import json

from . import datasets, db, ml

DEFAULT_GATES = {"min_oot": 200, "min_oot_pos": 30, "min_precision": 0.9, "min_recall": 0.3, "max_ece": 0.15,
                 "max_auc_drop_vs_baseline": 0.02}

SCHEMA = """
CREATE TABLE IF NOT EXISTS evaluations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, dataset_id INTEGER, dataset_sha256 TEXT, scorer TEXT, threshold REAL,
  metrics TEXT, gates TEXT, passed INTEGER DEFAULT 0, baseline_eval_id INTEGER, created_by TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


# ---------------- 评分器：fit(train_rows) 后 score(text) -> 违规概率 ----------------
class Majority:
    """常数基线：训练集违规比例。用来确认别的模型至少比瞎猜强。"""
    name = "majority"

    def fit(self, rows, calib=None):
        self.p = sum(r["y"] for r in rows) / len(rows) if rows else 0.0
        return self

    def score(self, texts):
        return [round(self.p, 4)] * len(texts)


class ContentLR:
    """纯 Python 内容模型（ml.ContentModel，字符 n-gram TF-IDF + 逻辑回归 + Platt）。回滚基线。"""
    name = "content_lr"

    def fit(self, rows, calib=None):
        heads = [{"any"} if r["y"] else set() for r in rows]
        cal = ([r["text"] for r in calib], [{"any"} if r["y"] else set() for r in calib]) if calib else None
        self.model = ml.ContentModel().fit([r["text"] for r in rows], heads, ["any"], cal)
        return self

    def score(self, texts):
        return [self.model.predict(t)["any"] for t in texts]


class ContentSK(ContentLR):
    """scikit-learn 内容模型（ml.SkContentModel），装了 requirements-ml.txt 才可用。"""
    name = "content_sk"

    def fit(self, rows, calib=None):
        heads = [{"any"} if r["y"] else set() for r in rows]
        cal = ([r["text"] for r in calib], [{"any"} if r["y"] else set() for r in calib]) if calib else None
        self.model = ml.SkContentModel().fit([r["text"] for r in rows], heads, ["any"], cal)
        return self


SCORERS = {"majority": Majority, "content_lr": ContentLR, "content_sk": ContentSK}


def available() -> list[str]:
    out = ["majority", "content_lr"]
    if ml.backends().get("sklearn"):
        out.append("content_sk")
    return out


# ---------------- 指标 ----------------
def _metrics(scores: list[float], y: list[int], th: float, scenes: list[str]) -> dict:
    tp = sum(s >= th and t for s, t in zip(scores, y))
    fp = sum(s >= th and not t for s, t in zip(scores, y))
    fn = sum(s < th and t for s, t in zip(scores, y))
    tn_ = len(y) - tp - fp - fn
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    per_scene = {}
    for sc in sorted(set(scenes)):
        idx = [i for i, s in enumerate(scenes) if s == sc]
        stp = sum(scores[i] >= th and y[i] for i in idx)
        sfp = sum(scores[i] >= th and not y[i] for i in idx)
        sfn = sum(scores[i] < th and y[i] for i in idx)
        per_scene[sc or "未分场景"] = {"n": len(idx), "pos": sum(y[i] for i in idx),
                                     "precision": round(stp / (stp + sfp), 4) if stp + sfp else None,
                                     "recall": round(stp / (stp + sfn), 4) if stp + sfn else None}
    return {"n": len(y), "pos": sum(y), "auc": ml.auc(scores, y), "ece": ml.ece(scores, y),
            "precision": round(p, 4) if p is not None else None, "recall": round(r, 4) if r is not None else None,
            "f1": round(2 * p * r / (p + r), 4) if p and r else None,
            "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn_}, "per_scene": per_scene}


def _rows(did: int, split: str) -> list[dict]:
    return [{"text": r["text"], "y": int(r["label"] == "violation"), "scene": r["scene"]} for r in datasets.items(did, split)]


def evaluate(dataset_id: int, scorer: str, actor: str, baseline_eval_id: int | None = None,
             gates: dict | None = None, golden_id: int | None = None) -> dict:
    from . import experiments
    d = datasets.get(dataset_id)
    if not d or d["status"] != "frozen":
        raise ValueError("只能评测已冻结的数据集")
    if experiments.is_golden(dataset_id):
        raise ValueError("黄金评测集不能当训练数据；请用其他数据集训练，并通过 golden_id 在黄金集上评测")
    if golden_id and (not experiments.is_golden(golden_id) or not datasets.verify(golden_id)["ok"]):
        raise ValueError("golden_id 必须是哈希核验通过的黄金集")
    if not datasets.verify(dataset_id)["ok"]:
        raise ValueError("数据集内容与冻结哈希不一致")
    if scorer not in available():
        raise ValueError(f"评分器不可用：{scorer}（可用：{', '.join(available())}）")
    g = {**DEFAULT_GATES, **(gates or {})}
    base = get(baseline_eval_id) if baseline_eval_id else None
    if baseline_eval_id and (not base or base["dataset_sha256"] != d["sha256"]):
        raise ValueError("对照评测必须使用同一个冻结数据集（哈希一致）")
    train, hold, oot = _rows(dataset_id, "train"), _rows(dataset_id, "holdout"), _rows(dataset_id, "oot")
    if not train or len({r["y"] for r in train}) < 2:
        raise ValueError("训练集为空或只有一种标签，无法训练")
    model = SCORERS[scorer]().fit(train, hold or None)
    hs = model.score([r["text"] for r in hold])
    th = ml.pick_threshold(hs, [r["y"] for r in hold], g["min_precision"]) if hold else 1.01
    metrics = {
        "train": {"n": len(train), "pos": sum(r["y"] for r in train)},
        "holdout": _metrics(hs, [r["y"] for r in hold], th, [r["scene"] for r in hold]),
        "oot": _metrics(model.score([r["text"] for r in oot]), [r["y"] for r in oot], th, [r["scene"] for r in oot]),
        "oot_cutoff": d["params"].get("oot_cutoff"),
    }
    o = metrics["oot"]
    checks = {
        "dataset_verified_real": d["source"] == "verified_real",
        "threshold_found": th <= 1.0,
        "min_oot": o["n"] >= g["min_oot"],
        "min_oot_pos": o["pos"] >= g["min_oot_pos"],
        "min_precision": o["precision"] is not None and o["precision"] >= g["min_precision"],
        "min_recall": o["recall"] is not None and o["recall"] >= g["min_recall"],
        "max_ece": o["ece"] is not None and o["ece"] <= g["max_ece"],
    }
    if golden_id:  # V2 No.014：黄金集只打分，不参与训练和阈值选择
        gold = [{"text": r["text"], "y": int(r["label"] == "violation"), "scene": r["scene"]} for r in datasets.items(golden_id)]
        leak = experiments.leakage(dataset_id, golden_id)
        metrics["golden"] = {**_metrics(model.score([r["text"] for r in gold]), [r["y"] for r in gold], th, [r["scene"] for r in gold]),
                             "dataset_id": golden_id, "sha256": datasets.get(golden_id)["sha256"], "leakage": leak}
        checks["golden_no_leak"] = leak["ok"]
    if base:
        b_auc, c_auc = base["metrics"]["oot"]["auc"], o["auc"]
        checks["not_worse_than_baseline"] = b_auc is None or (c_auc is not None and c_auc >= b_auc - g["max_auc_drop_vs_baseline"])
    passed = all(checks.values())
    eid = db.x("""INSERT INTO evaluations(dataset_id,dataset_sha256,scorer,threshold,metrics,gates,passed,baseline_eval_id,
                  created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (dataset_id, d["sha256"], scorer, th, json.dumps(metrics, ensure_ascii=False),
                json.dumps({"limits": g, "checks": checks}, ensure_ascii=False), int(passed), baseline_eval_id, actor, db.now()))
    out = get(eid)
    out["_model"] = model
    return out


def get(eid: int | None) -> dict | None:
    e = db.one("SELECT * FROM evaluations WHERE id=?", (eid,)) if eid else None
    if e:
        e["metrics"], e["gates"], e["passed"] = json.loads(e["metrics"]), json.loads(e["gates"]), bool(e["passed"])
    return e


def listing(dataset_id: int | None = None) -> list[dict]:
    rows = db.q("SELECT id FROM evaluations" + (" WHERE dataset_id=?" if dataset_id else "") + " ORDER BY id DESC LIMIT 200",
                (dataset_id,) if dataset_id else ())
    return [get(r["id"]) for r in rows]


def compare(a: int, b: int) -> dict:
    ea, eb = get(a), get(b)
    if not ea or not eb:
        raise ValueError("评测记录不存在")
    if ea["dataset_sha256"] != eb["dataset_sha256"]:
        raise ValueError("两次评测用的不是同一个冻结数据集，不能直接对比")
    keys = ("auc", "ece", "precision", "recall", "f1")
    diff = {}
    for split in ("holdout", "oot"):
        diff[split] = {k: {"a": ea["metrics"][split][k], "b": eb["metrics"][split][k],
                           "b_minus_a": round(eb["metrics"][split][k] - ea["metrics"][split][k], 4)
                           if ea["metrics"][split][k] is not None and eb["metrics"][split][k] is not None else None}
                       for k in keys}
    return {"dataset_sha256": ea["dataset_sha256"], "a": {"id": a, "scorer": ea["scorer"], "passed": ea["passed"]},
            "b": {"id": b, "scorer": eb["scorer"], "passed": eb["passed"]}, "diff": diff}


def manifest_block(eid: int) -> dict:
    """写进模型 meta.json 的 dataset / evaluation 段（ml._eligible 读取这些字段）。不改变任何模型状态。"""
    e = get(eid)
    if not e:
        raise ValueError("评测记录不存在")
    d = datasets.get(e["dataset_id"])
    return {"synthetic_only": d["source"] != "verified_real",
            "dataset": {"source": d["source"], "sha256": d["sha256"], "name": d["name"], "version": d["version"],
                        "n": d["stats"].get("total")},
            "evaluation": {"eval_id": eid, "scorer": e["scorer"], "temporal_holdout": True, "passed": e["passed"],
                           "oot_cutoff": e["metrics"].get("oot_cutoff"), "oot": {k: e["metrics"]["oot"][k] for k in
                                                                                 ("n", "pos", "auc", "ece", "precision", "recall")},
                           "gates": e["gates"]},
            "metrics": e["metrics"]["oot"], "threshold": e["threshold"]}
