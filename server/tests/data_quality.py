"""样本数据质量检查（V0.3）。只输出汇总数字，不输出样本原文（样本不公开）。

检查项：
- 规模与分布：标签 × 场景、dev/holdout 划分、数据来源（data_source）
- 重复：完全重复（标准化后）、近似重复（SimHash 汉明距离 ≤ 6），尤其是跨 dev/holdout 的重复（会让独立验证集失效）
- 同文异标：同一段文字标签不同（标注噪声）
- 标签泄露：单个元数据字段（违规史、信用分、陷阱字段等）按阈值就能高纯度区分标签 → 不能作为规则/模型特征
- 模板化：高频开头/结尾（合成数据常见），模型会学到模板而不是语义

用法（server 目录）：
  .venv\\Scripts\\python -m tests.data_quality data/samples/samples.jsonl [--out data/eval/data_quality.md]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import textnorm as tn  # noqa: E402
from tests.eval_samples import normalize, split_of, split_of_id  # noqa: E402


def target_text(n: dict) -> str:
    acc = [it["text"] for it in n["items"] if it.get("author") == n["accused"] and it.get("text")]
    return "\n".join(acc) or "\n".join(it["text"] for it in n["items"] if it.get("text"))


def leak_scan(rows: list[dict], field: str, min_support: float = 0.05, min_purity: float = 0.95) -> list[dict]:
    """对数值字段找阈值：x>=t 的样本里某个标签占比 ≥ min_purity 且样本量 ≥ min_support → 疑似泄露。"""
    vals = sorted({r[field] for r in rows if isinstance(r.get(field), (int, float))})
    out = []
    n = len(rows)
    for t in vals:
        for side, sel in ((">=", [r for r in rows if isinstance(r.get(field), (int, float)) and r[field] >= t]),
                          ("<=", [r for r in rows if isinstance(r.get(field), (int, float)) and r[field] <= t])):
            if len(sel) < max(10, n * min_support) or len(sel) == n:
                continue
            lab, k = Counter(r["label"] for r in sel).most_common(1)[0]
            if k / len(sel) >= min_purity:
                out.append({"field": field, "rule": f"{field} {side} {t}", "support": len(sel), "label": lab,
                            "purity": round(k / len(sel), 3)})
    # 只留每个方向支持度最大的一条
    best = {}
    for o in out:
        key = (o["field"], o["rule"].split()[1], o["label"])
        if key not in best or o["support"] > best[key]["support"]:
            best[key] = o
    return list(best.values())


def analyse(raw: list[dict]) -> dict:
    rows = []
    for i, s in enumerate(raw):
        n = normalize(s, i)
        txt = target_text(n)
        rows.append({"id": n["id"], "label": n["label"], "scene": n["scene"], "split": split_of(n["id"], target_text(n)), "split_id": split_of_id(n["id"]),
                     "data_source": s.get("data_source", "synthetic"), "prior": n.get("prior", 0), "cred": n.get("cred", 70),
                     "n_items": len(n["items"]), "n_edits": len(n["edits"]), "has_trap": bool(n["trap"]),
                     "text_len": len(tn.squash(txt)), "sq": tn.squash(txt), "sim": tn.simhash(txt)})
    rep: dict = {"n": len(rows)}
    rep["label"] = dict(Counter(r["label"] for r in rows))
    rep["split"] = dict(Counter(r["split"] for r in rows))
    rep["data_source"] = dict(Counter(r["data_source"] for r in rows))
    tab = defaultdict(Counter)
    for r in rows:
        tab[r["scene"]][r["label"]] += 1
    rep["scene_label"] = {k: dict(v) for k, v in sorted(tab.items())}

    # 重复
    by_sq = defaultdict(list)
    for r in rows:
        if r["sq"]:
            by_sq[r["sq"]].append(r)
    groups = [g for g in by_sq.values() if len(g) > 1]
    rep["exact_dup_groups"] = len(groups)
    rep["exact_dup_rows"] = sum(len(g) for g in groups)
    rep["exact_dup_cross_split"] = sum(len({r["split"] for r in g}) > 1 for g in groups)
    rep["exact_dup_cross_split_old_id"] = sum(len({r["split_id"] for r in g}) > 1 for g in groups)
    rep["same_text_diff_label"] = sum(len({r["label"] for r in g}) > 1 for g in groups)
    # 近似重复：按 4 段 16 位分桶找候选，再算汉明距离
    buckets = defaultdict(list)
    for idx, r in enumerate(rows):
        if r["text_len"] >= 8:
            for b in range(4):
                buckets[(b, (r["sim"] >> (16 * b)) & 0xFFFF)].append(idx)
    pairs = set()
    for ids in buckets.values():
        if len(ids) > 200:
            continue
        for a in range(len(ids)):
            for b in range(a + 1, len(ids)):
                i, j = ids[a], ids[b]
                if rows[i]["sq"] != rows[j]["sq"] and tn.hamming(rows[i]["sim"], rows[j]["sim"]) <= 6:
                    pairs.add((min(i, j), max(i, j)))
    rep["near_dup_pairs"] = len(pairs)
    rep["near_dup_cross_split"] = sum(rows[i]["split"] != rows[j]["split"] for i, j in pairs)
    rep["near_dup_diff_label"] = sum(rows[i]["label"] != rows[j]["label"] for i, j in pairs)

    # 泄露
    leaks = []
    for fld in ("prior", "cred", "n_items", "n_edits", "text_len"):
        leaks += leak_scan(rows, fld)
    trap = Counter((r["has_trap"], r["label"]) for r in rows)
    rep["trap_vs_label"] = {f"{'有陷阱' if k[0] else '无陷阱'}/{k[1]}": v for k, v in sorted(trap.items())}
    rep["leaks"] = sorted(leaks, key=lambda x: -x["support"])

    # 模板化
    heads = Counter(r["sq"][:6] for r in rows if len(r["sq"]) >= 12)
    tails = Counter(r["sq"][-6:] for r in rows if len(r["sq"]) >= 12)
    rep["template_top_head_share"] = round(sum(v for _, v in heads.most_common(10)) / max(1, len(rows)), 3)
    rep["template_top_tail_share"] = round(sum(v for _, v in tails.most_common(10)) / max(1, len(rows)), 3)
    rep["short_text_rows"] = sum(r["text_len"] < 8 for r in rows)
    return rep


def to_md(rep: dict) -> str:
    L = ["# 样本数据质量报告", "", f"样本数：{rep['n']}（只列汇总，不含原文）", "",
         "## 分布", "", f"- 标签：{rep['label']}", f"- 划分：{rep['split']}", f"- 数据来源：{rep['data_source']}", "",
         "| 场景 | " + " | ".join(("violation", "no_violation", "uncertain")) + " |", "|---|---:|---:|---:|"]
    for sc, c in rep["scene_label"].items():
        L.append(f"| {sc} | " + " | ".join(str(c.get(k, 0)) for k in ("violation", "no_violation", "uncertain")) + " |")
    L += ["", "## 重复", "",
          f"- 完全重复组（标准化后）：{rep['exact_dup_groups']} 组 / {rep['exact_dup_rows']} 条；跨 dev/holdout：{rep['exact_dup_cross_split']} 组（按文本分组划分；旧的按编号划分是 {rep['exact_dup_cross_split_old_id']} 组）；同文异标：{rep['same_text_diff_label']} 组",
          f"- 近似重复对（SimHash ≤ 6）：{rep['near_dup_pairs']}；跨划分：{rep['near_dup_cross_split']}；标签不同：{rep['near_dup_diff_label']}",
          f"- 有效字数 < 8 的短文本：{rep['short_text_rows']}", "",
          "## 标签泄露（单字段阈值即可高纯度区分标签，这些字段禁止作为规则条件或模型特征）", ""]
    if rep["leaks"]:
        L += ["| 条件 | 覆盖样本 | 标签 | 纯度 |", "|---|---:|---|---:|"]
        L += [f"| {x['rule']} | {x['support']} | {x['label']} | {x['purity']:.1%} |" for x in rep["leaks"]]
    else:
        L.append("未发现。")
    L += ["", f"陷阱字段与标签：{rep['trap_vs_label']}", "",
          "## 模板化", "", f"- 最常见 10 种开头覆盖：{rep['template_top_head_share']:.1%}；结尾：{rep['template_top_tail_share']:.1%}",
          "- 合成数据只能做工程验证，不能证明线上效果。"]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    raw = [json.loads(l) for l in Path(a.path).read_text(encoding="utf-8").splitlines() if l.strip()]
    md = to_md(analyse(raw))
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
