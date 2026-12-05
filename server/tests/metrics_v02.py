"""规则引擎升级前后对比（V0.2 验收指标）。只读评测结果，不调模型。

用法（在 server 目录下）：
  .venv\\Scripts\\python -m tests.metrics_v02 升级前的results.jsonl 升级后的results.jsonl [--out 报告.md]

指标口径（缺少可靠人工标签的一律标「待验证」）：
- 规则覆盖率：有任何「生效」规则/硬规则命中的案件占比（影子命中另列）
- 规则分流率：没有送去 LLM 研判的案件占比
- 规则独立结案率：规则单独办结（不调 LLM、不经人工）的占比；「待补证」单列，不算结案
- 违规精确率 / 召回率：以样本标签为准，流水线最终给出的「违规」意见
- 高危漏放率：高危场景（开盒、诈骗）标签为违规的样本里，被自动驳回/证据不足结案/待补证/复用驳回的占比
- 正常内容误杀率：标签为不违规的样本里，最终被处罚或仍被隐藏的占比
- LLM 调用率、最终人工介入率
- 单案件处理成本 / 处理时长：没有 token 与耗时日志，只能用 LLM 调用次数近似 → 待验证
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

HIGH_RISK_SCENES = {"doxxing", "privacy", "fraud", "threat"}
RULES_CLOSED = {"dismissed", "merged", "executed", "closed_insufficient"}


def load(p: str) -> list[dict]:
    return [r for r in (json.loads(l) for l in Path(p).read_text(encoding="utf-8").splitlines() if l.strip()) if "error" not in r]


def split_of(sid: str) -> str:
    import hashlib
    return "holdout" if int(hashlib.sha1(("v02-holdout|" + str(sid)).encode()).hexdigest(), 16) % 10 < 3 else "dev"


def llm_called(r: dict) -> bool:
    if "llm_called" in r:
        return r["llm_called"]
    return r.get("pre_next") in (None, "investigate")  # 旧结果：没有 pre_next 的是全量走 LLM 的基线


def applied(r: dict) -> list[str]:
    out = [h.split(":", 1)[1] for h in r.get("hard_hits", []) if not h.startswith("flag:")]
    for st in (r.get("rule_hits") or {}).values():
        out += st.get("applied", [])
    if not r.get("rule_hits") and r.get("pre_next") == "human":
        out.append("SHORT-TO-HUMAN(v4)")
    return out


def shadow(r: dict) -> list[str]:
    return [x for st in (r.get("rule_hits") or {}).values() for x in st.get("shadow", [])]


def _r(a, b):
    return a / b if b else None


def metrics(rows: list[dict]) -> dict:
    n = len(rows)
    lab = lambda l: [r for r in rows if r["label"] == l]  # noqa: E731
    pv = [r for r in rows if r["pred"] == "violation"]
    no_llm = [r for r in rows if not llm_called(r)]
    closed = [r for r in no_llm if r["status"] in RULES_CLOSED]
    hr = [r for r in rows if r["scene"] in HIGH_RISK_SCENES and r["label"] == "violation"]
    hr_miss = [r for r in hr if r["status"] in ("dismissed", "closed_insufficient", "needs_evidence")
               or r.get("pre_next") == "reused_dismissed"]
    normal = lab("no_violation")
    killed = [r for r in normal if r["status"] == "executed" or r.get("hidden")]
    und = lab("uncertain")
    return {
        "n": n,
        "rule_coverage": _r(sum(bool(applied(r)) for r in rows), n),
        "shadow_coverage": _r(sum(bool(shadow(r)) for r in rows), n) if any("rule_hits" in r for r in rows) else None,
        "diversion": _r(len(no_llm), n),
        "independent_close": _r(len(closed), n),
        "needs_evidence": _r(sum(r["status"] == "needs_evidence" for r in rows), n),
        "precision": _r(sum(r["label"] == "violation" for r in pv), len(pv)),
        "recall": _r(sum(r["pred"] == "violation" for r in lab("violation")), len(lab("violation"))),
        "high_risk_miss": _r(len(hr_miss), len(hr)), "high_risk_n": len(hr),
        "normal_kill": _r(len(killed), len(normal)), "normal_hidden_at_end": sum(bool(r.get("hidden")) for r in normal),
        "auto_dismiss": sum(r["status"] == "dismissed" and r.get("decided_by") == "rules" for r in rows),
        "auto_dismiss_wrong": sum(r["status"] == "dismissed" and r.get("decided_by") == "rules" and r["label"] != "no_violation" for r in rows),
        "llm_rate": _r(sum(llm_called(r) for r in rows), n),
        "human_rate": _r(sum(r["status"] == "pending_review" for r in rows), n),
        "undecidable_to_evidence": _r(sum(r["status"] == "needs_evidence" for r in und), len(und)),
        "needs_evidence_wrong": sum(r["status"] == "needs_evidence" and r["label"] != "uncertain" for r in rows),
    }


EXPECT = {"punish_candidate": "violation", "protect": "violation", "reuse_executed": "violation",
          "reuse_dismissed": "no_violation", "needs_evidence": "uncertain"}


def per_rule(rows: list[dict], cfg: dict) -> list[dict]:
    """各规则增量贡献：命中数（生效/影子）、命中样本的标签分布、按动作预期算的精确率、作为终结动作的案件数。"""
    acts = {r["rule_id"]: r["action"]["type"] for r in cfg.get("registry", [])}
    names = {r["rule_id"]: r["rule_name"] for r in cfg.get("registry", [])}
    agg: dict = defaultdict(lambda: {"enforce": 0, "shadow": 0, "labels": Counter(), "decided": 0, "decided_labels": Counter()})
    for r in rows:
        for st in (r.get("rule_hits") or {}).values():
            for k, ids in (("enforce", st.get("applied", [])), ("shadow", st.get("shadow", []))):
                for i in ids:
                    agg[i][k] += 1
                    agg[i]["labels"][r["label"]] += 1
        if r.get("decided_rule"):
            agg[r["decided_rule"]]["decided"] += 1
            agg[r["decided_rule"]]["decided_labels"][r["label"]] += 1
    out = []
    for rid, a in sorted(agg.items()):
        want = EXPECT.get(acts.get(rid, ""))
        tot = sum(a["labels"].values())
        out.append({"rule_id": rid, "name": names.get(rid, rid), "action": acts.get(rid, ""), **{k: a[k] for k in ("enforce", "shadow", "decided")},
                    "labels": dict(a["labels"]), "precision": _r(a["labels"].get(want, 0), tot) if want else None})
    return out


def fmt(x, pct=True):
    if x is None:
        return "-"
    return f"{x:.1%}" if pct and isinstance(x, float) else str(x)


ROWS = [("规则覆盖率（生效规则/硬规则命中）", "rule_coverage"), ("影子规则覆盖率", "shadow_coverage"),
        ("规则分流率（不调 LLM）", "diversion"), ("规则独立结案率", "independent_close"), ("待补证占比", "needs_evidence"),
        ("违规精确率", "precision"), ("违规召回率", "recall"), ("高危漏放率", "high_risk_miss"),
        ("正常内容误杀率", "normal_kill"), ("自动驳回数", "auto_dismiss"), ("自动驳回出错数", "auto_dismiss_wrong"),
        ("LLM 调用率", "llm_rate"), ("最终人工介入率", "human_rate"),
        ("「判断不了」样本进补证的比例", "undecidable_to_evidence"), ("补证分流出错数（标签不是判断不了）", "needs_evidence_wrong")]


def table(runs: dict[str, dict]) -> list[str]:
    names = list(runs)
    out = ["| 指标 | " + " | ".join(names) + " |", "|---|" + "---:|" * len(names)]
    for label, k in ROWS:
        out.append(f"| {label} | " + " | ".join(fmt(runs[nm].get(k)) for nm in names) + " |")
    out.append("| 单案件处理成本 / 处理时长 | " + " | ".join(["待验证（无 token/耗时日志，可用 LLM 调用率近似）"] * len(names)) + " |")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+", help="名字=results.jsonl，第一个当作「升级前」")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    cfg = json.loads((Path(__file__).resolve().parent.parent / "rules.default.json").read_text(encoding="utf-8"))
    runs = {}
    for spec in a.runs:
        nm, p = spec.split("=", 1)
        runs[nm] = load(p)
    lines = ["# 规则引擎 V0.2 升级前后对比", "",
             "数据：1000 条合成标注样本（Work Buddy 生成）。所有数字以样本标签为准，**样本标签不是真实人工标注，全部指标待线上人工抽检验证**。",
             "升级后的数字来自回放：复用基线那一轮 LLM 的结论，只重跑规则层，没有新的模型调用。", ""]
    for part in ("all", "dev", "holdout"):
        sub = {nm: metrics([r for r in rows if part == "all" or split_of(r["id"]) == part]) for nm, rows in runs.items()}
        title = {"all": "全部 1000 条", "dev": "开发集（dev，约 70%）", "holdout": "独立验证集（holdout，约 30%，V0.2 规则没有在上面调过）"}[part]
        lines += [f"## {title}", ""] + table(sub) + [""]
    last = list(runs)[-1]
    lines += ["## 各规则增量贡献（升级后，全部样本）", "",
              "命中=条件满足的样本数；终结=由这条规则决定去向的样本数；精确率按动作预期算（处罚候选/保护→违规，复用驳回→不违规，补证→判断不了）。影子规则的命中没有改变任何结果。", "",
              "| 规则 | 动作 | 生效命中 | 影子命中 | 终结 | 标签分布 | 精确率 |", "|---|---|---:|---:|---:|---|---:|"]
    for x in per_rule(runs[last], cfg):
        lab = "、".join(f"{k}:{v}" for k, v in sorted(x["labels"].items()))
        lines.append(f"| {x['rule_id']} {x['name']} | {x['action']} | {x['enforce']} | {x['shadow']} | {x['decided']} | {lab} | {fmt(x['precision'])} |")
    txt = "\n".join(lines)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")
    print(txt)


if __name__ == "__main__":
    main()
