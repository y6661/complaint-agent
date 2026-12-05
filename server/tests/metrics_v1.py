"""评测对比（V0.3 起的统一口径，app/metrics.py）。只读评测结果，不调模型。

用法（server 目录）：
  .venv\\Scripts\\python -m tests.metrics_v1 基线=runs/A/results.jsonl 新版=runs/B/results.jsonl [--out 报告.md]

和 metrics_v02 的区别：
- 分流 / 保护 / 最终结案三段分开，每个案件每段只计一次；
- 自动化判定率不含待补证、待人工、临时隐藏、证据不足结案、去重结案；
- 除了原来按 id 的 holdout，再给一个「按文本分组」的 holdout（重复文本不跨划分），原 holdout 有 127 组重复文本泄露。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import metrics  # noqa: E402

HIGH = {"doxxing", "privacy", "fraud", "threat"}


def load(p: str) -> list[dict]:
    return [r for r in (json.loads(l) for l in Path(p).read_text(encoding="utf-8").splitlines() if l.strip()) if "error" not in r]


def id_split(sid: str) -> str:
    return "holdout" if int(hashlib.sha1(("v02-holdout|" + str(sid)).encode()).hexdigest(), 16) % 10 < 3 else "dev"


def _row(r: dict) -> dict:
    return {**r, "scene": r.get("scene"), "llm_called": r.get("llm_called", r.get("pre_next") in (None, "investigate"))}


def fmt(x):
    if x is None:
        return "-"
    return f"{x:.1%}" if isinstance(x, float) else str(x)


ROWS = [("自动化判定率（规则独立处罚/驳回）", "f", "auto_judgment_rate"), ("去重结案率（合并/复用）", "f", "dedupe_close_rate"),
        ("仍未结案（待人工/待补证/研判中）", "f", "open_rate"), ("其中待补证", "f", "needs_evidence_open"),
        ("曾临时保护", "f", "protected"), ("结束时仍隐藏且未结案", "f", "hidden_open"),
        ("LLM 调用率", "f", "llm_rate"), ("人工介入率", "f", "human_rate"),
        ("违规精确率", "q", "precision"), ("违规召回率", "q", "recall"), ("高危漏放率", "q", "high_risk_miss"),
        ("正常内容误杀率", "q", "normal_kill"), ("自动处罚数 / 错误数", "q2", ("auto_execute", "auto_execute_wrong")),
        ("自动驳回数 / 错误数", "q2", ("auto_dismiss", "auto_dismiss_wrong"))]


def table(runs: dict) -> list[str]:
    names = list(runs)
    out = ["| 指标 | " + " | ".join(names) + " |", "|---|" + "---:|" * len(names)]
    for label, kind, k in ROWS:
        cells = []
        for nm in names:
            fu, qu = runs[nm]
            if kind == "f":
                cells.append(fmt(fu.get(k)))
            elif kind == "q":
                cells.append(fmt(qu.get(k)))
            else:
                cells.append(f"{qu.get(k[0])} / {qu.get(k[1])}")
        out.append(f"| {label} | " + " | ".join(cells) + " |")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--out", default="")
    ap.add_argument("--samples", default="data/samples/samples.jsonl", help="用样本文本做按文本分组的 holdout 划分")
    a = ap.parse_args()
    from tests.eval_samples import normalize, sample_text, split_of
    text_split = {}
    if Path(a.samples).exists():
        for i, line in enumerate(l for l in Path(a.samples).read_text(encoding="utf-8").splitlines() if l.strip()):
            n = normalize(json.loads(line), i)
            text_split[str(n["id"])] = split_of(n["id"], sample_text(n))
    runs = {}
    for spec in a.runs:
        nm, p = spec.split("=", 1)
        runs[nm] = [_row(r) for r in load(p)]
    L = ["# 评测对比（统一指标口径 V0.3+）", "",
         "数据：1000 条合成标注样本。评测模式 human_confirm_all（处罚一律人工确认），所以「自动化判定」主要来自规则驳回/去重；",
         "升级后的数字来自回放（复用基线 LLM 结论，只重跑规则层），没有新的模型调用。全部数字待真实人工标注数据验证。", ""]
    for part in ("all", "holdout"):
        sub = {}
        for nm, rows in runs.items():
            rs = [r for r in rows if part == "all" or text_split.get(str(r["id"]), r.get("split") or id_split(r["id"])) == part]
            sub[nm] = (metrics.funnel(rs), metrics.quality(rs))
        L += [f"## {'全部' if part == 'all' else '独立验证集（按标准化文本分组划分，约 30%；同一文本不跨划分）'}", ""] + table(sub) + [""]
    last = list(runs)[-1]
    fu = metrics.funnel(runs[last])
    L += [f"## 「{last}」初始分流（每案只计一次）", "", "| 去向 | 数量 |", "|---|---:|"]
    L += [f"| {k} | {v} |" for k, v in fu["first_route"].items()]
    L += ["", "| 结案类型 | 数量 |", "|---|---:|"] + [f"| {k} | {v} |" for k, v in fu["closure"].items()]
    rt = Counter((r.get("routing") or {}).get("shadow_path", "（无记录）") for r in runs[last])
    if any(r.get("routing") for r in runs[last]):
        L += ["", "## 决策矩阵影子路径（模型/检索信号未生效，只记录）", "", "| 影子路径 | 数量 |", "|---|---:|"]
        L += [f"| {k} | {v} |" for k, v in rt.most_common()]
    md = "\n".join(L)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
