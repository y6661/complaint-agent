"""检索评测（V0.5）：BM25 / 向量 / 混合三种方式对比。不调模型，只输出汇总数字。

做法：
- 按「文本分组」划分（同一段标准化文本只会落在一边），dev 入库（违规 → violation 库，不违规 → normal 库），holdout 当查询。
  分组划分是因为数据质量检查发现 1000 条里有 127 组完全重复跨了原来的 dev/holdout，按 id 划分会高估检索效果。
- 相关 = 同场景且同标签（uncertain 样本不入库、不当查询）。
- 指标：Recall@K（命中相关数 / min(相关总数, K)，截断召回）、P@K、MRR、nDCG@K；外加「近邻投票」准确率
  （前 K 条多数标签 = 查询标签），这是向量信号在决策矩阵里能贡献的上限参考。

用法（server 目录）：.venv\\Scripts\\python -m tests.eval_retrieval data/samples/samples.jsonl [--k 5] [--out 报告.md]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="eval-retrieval-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import textnorm as tn  # noqa: E402
from app import vectors  # noqa: E402
from tests.data_quality import target_text  # noqa: E402
from tests.eval_samples import normalize  # noqa: E402


def group_split(text: str) -> str:
    return "holdout" if int(hashlib.sha1(("v05-group|" + tn.squash(text)).encode()).hexdigest(), 16) % 10 < 3 else "dev"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    rows = []
    for i, line in enumerate(Path(a.path).read_text(encoding="utf-8").splitlines()):
        if line.strip():
            n = normalize(json.loads(line), i)
            t = target_text(n)
            if n["label"] in ("violation", "no_violation") and tn.squash(t):
                rows.append({"id": n["id"], "scene": n["scene"], "label": n["label"], "text": t, "split": group_split(t)})
    dev = [r for r in rows if r["split"] == "dev"]
    hold = [r for r in rows if r["split"] == "holdout"]
    for r in dev:
        vectors.add("violation" if r["label"] == "violation" else "normal", r["text"], ref=r["id"], label=r["label"],
                    scene=r["scene"], data_source="synthetic")
    k = a.k
    res = {}
    for mode in ("bm25", "vector", "hybrid"):
        ranked, tot, vote = [], [], 0
        for q in hold:
            hits = vectors.search(q["text"], ("violation", "normal"), k=50, mode=mode)
            rel = [int(h["scene"] == q["scene"] and h["label"] == q["label"]) for h in hits]
            ranked.append(rel)
            tot.append(sum(r["scene"] == q["scene"] and r["label"] == q["label"] for r in dev))
            top = Counter(h["label"] for h in hits[:k]).most_common(1)
            vote += bool(top) and top[0][0] == q["label"]
        res[mode] = {**vectors.ir_metrics(ranked, tot, k), "knn_vote_acc": round(vote / len(hold), 4) if hold else None}
    L = ["# 检索评测（BM25 / 向量 / 混合）", "",
         f"入库（dev，按文本分组划分）：{len(dev)} 条；查询（holdout）：{len(hold)} 条；K={k}；向量化器：{vectors.embedder().name}。",
         "相关 = 同场景且同标签。数据是合成样本，数字只做工程对比，不代表线上效果。", "",
         "| 方式 | " + " | ".join(next(iter(res.values())).keys()) + " |", "|---|" + "---:|" * len(next(iter(res.values())))]
    for m, v in res.items():
        L.append(f"| {m} | " + " | ".join(f"{x:.3f}" if isinstance(x, float) else str(x) for x in v.values()) + " |")
    md = "\n".join(L)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
