"""训练内容模型（V0.6）。只用文本，不用任何元数据（违规史等是标签泄露源）。

- 按标准化文本分组划分：train 70% / holdout 30%；train 里再按分组切 20% 做 Platt 校准集。
- 头：any（任意违规）+ 每个场景一个头（该场景下违规）。
- 阈值：在校准集上找精确率 ≥ 95% 的最低阈值，holdout 上报告该阈值的精确率/召回率。
- 产物登记进模型注册表，状态 shadow；用合成样本训练的版本标记 synthetic_only，不能上线。

用法（server 目录）：.venv\\Scripts\\python -m tools.train_content data/samples/samples.jsonl [--backend sk] [--out 报告.md]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import ml  # noqa: E402
from app import textnorm as tn  # noqa: E402
from tests.data_quality import target_text  # noqa: E402
from tests.eval_samples import normalize  # noqa: E402


def lab(r: dict) -> set:
    return {"any", r["scene"]} if r["label"] == "violation" else set()


def load(path: str):
    """读样本 → 行、按标准化文本分组的 train / calib / holdout 划分、头列表。所有内容模型对照都用这一份。"""
    raw = Path(path).read_text(encoding="utf-8")
    rows = []
    for i, line in enumerate(raw.splitlines()):
        if not line.strip():
            continue
        s = json.loads(line)
        n = normalize(s, i)
        t = target_text(n)
        if n["label"] in ("violation", "no_violation") and tn.squash(t):
            rows.append({"text": t, "label": n["label"], "scene": n["scenario"], "split": ml.group_split(t),
                         "calib": ml.group_split(t, "v06-calib") == "holdout", "src": s.get("data_source", "synthetic")})
    train = [r for r in rows if r["split"] == "train" and not r["calib"]]
    calib = [r for r in rows if r["split"] == "train" and r["calib"]]
    hold = [r for r in rows if r["split"] == "holdout"]
    heads = ["any"] + sorted({r["scene"] for r in rows if r["label"] == "violation"})
    return raw, rows, train, calib, hold, heads


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--backend", default="py", choices=["py", "sk", "sk-emb"], help="py=纯 Python；sk=scikit-learn；sk-emb=sklearn + 句向量（需 EMBEDDER=st:...）")
    a = ap.parse_args()
    raw, rows, train, calib, hold, heads = load(a.path)
    t0 = time.time()
    m = (ml.SkContentModel(use_emb=a.backend == "sk-emb") if a.backend.startswith("sk") else ml.ContentModel()).fit([r["text"] for r in train], [lab(r) for r in train], heads,
                              calib=([r["text"] for r in calib], [lab(r) for r in calib]))
    train_s = round(time.time() - t0, 1)
    metrics, thresholds = {}, {}
    pm = getattr(m, "predict_many", None) or (lambda ts: [m.predict(t) for t in ts])
    pc, ph = pm([r["text"] for r in calib]), pm([r["text"] for r in hold])
    for h in heads:
        cs = [p[h] for p in pc]
        th = ml.pick_threshold(cs, [int(h in lab(r)) for r in calib], 0.95)
        hs = [p[h] for p in ph]
        hy = [int(h in lab(r)) for r in hold]
        thresholds[h] = th
        metrics[h] = {"auc": ml.auc(hs, hy), "ece": ml.ece(hs, hy), "pos": sum(hy), **ml.pr_at(hs, hy, th)}
    srcs = Counter(r["src"] for r in rows)
    meta = {"dataset": {"path": a.path, "sha1": hashlib.sha1(raw.encode()).hexdigest()[:12], "n_train": len(train),
                        "n_calib": len(calib), "n_holdout": len(hold), "data_source": dict(srcs), "split": "group-by-normalized-text"},
            "features": "字符 1~3 元组 TF-IDF（只用被举报人发言文本）", "heads": heads, "metrics": metrics,
            "threshold": thresholds, "train_seconds": train_s, "backend": a.backend, "libs": ml.backends(), "synthetic_only": set(srcs) <= {"synthetic"},
            "top_features_any": m.explain("加微信 刷单 返利 兼职 日赚", "any")}
    ver = None if a.no_register else ml.save_model("content", m, meta)
    L = ["# 内容模型训练报告", "", f"后端：{a.backend}；版本：{ver or '（未登记）'}；训练 {len(train)} / 校准 {len(calib)} / 验证 {len(hold)}；耗时 {train_s}s",
         f"数据来源：{dict(srcs)} → {'只用合成数据，仅工程验证，不能上线' if meta['synthetic_only'] else ''}", "",
         "| 头 | AUC | ECE | 正例 | 阈值(校准集 P≥95%) | holdout 精确率 | holdout 召回率 | 触发数 |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for h, x in metrics.items():
        L.append(f"| {h} | {x['auc']} | {x['ece']} | {x['pos']} | {x['threshold']} | {x['precision']} | {x['recall']} | {x['flagged']} |")
    L += ["", "阈值 1.01 = 校准集上找不到精确率达标的阈值，该头永不触发。"]
    md = "\n".join(L)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
