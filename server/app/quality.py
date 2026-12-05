"""V2 Batch 2：真实样本质量管理。

对导入样本（以及某个数据集）出一份质量报告，问题按严重程度列出：
- 入库：有效 / 重复 / 隔离 / 被拒，被拒原因分布；脱敏残留复查；
- 重复：完全重复、近似重复（SimHash 汉明距离 ≤ 3），以及重复样本之间的人工结论冲突；
- 标注：双人一致率、Cohen's kappa、待仲裁数量、平台原始结论与人工结论的一致率（衡量平台结论能否当弱标签）；
- 分布：标签、场景、来源、月份；
- 数据集泄漏：同一文本组跨划分、近似重复跨 train 与测试集、训练集晚于时间切点、字段泄漏（某个字段值几乎决定标签）。
"""
from __future__ import annotations

import json
from collections import Counter

from . import datasets, db, privacy, sample_labels
from . import textnorm as tn

NEAR_DIST = 3


def _near_pairs(rows: list[dict], limit: int = 5000) -> list[tuple[int, int]]:
    """SimHash 分 4 段做桶，段相同的才比较，避免 O(n²)。"""
    rows = rows[:limit]
    hs = {r["id"]: int(r["simhash"] or "0", 16) for r in rows if len(tn.squash(r["text"])) >= 8}
    buckets: dict[tuple, list[int]] = {}
    for rid, h in hs.items():
        for k in range(4):
            buckets.setdefault((k, (h >> (16 * k)) & 0xFFFF), []).append(rid)
    pairs = set()
    for ids in buckets.values():
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = sorted((ids[i], ids[j]))
                if (a, b) not in pairs and tn.hamming(hs[a], hs[b]) <= NEAR_DIST:
                    pairs.add((a, b))
    return sorted(pairs)


def field_leaks(rows: list[dict], fields: list[str], min_support: float = 0.05, min_purity: float = 0.95,
                min_count: int = 10) -> list[dict]:
    """某字段取值覆盖 ≥5% 且至少 10 条样本、其中 ≥95% 同一标签 → 可能是泄露特征（与 tests/data_quality.leak_scan 同口径，
    另加最少条数，避免小样本里只出现一两次的取值被误报）。"""
    out = []
    n = len(rows)
    for f in fields:
        groups: dict[str, Counter] = {}
        for r in rows:
            groups.setdefault(str(r.get(f, "")), Counter())[r["label"]] += 1
        for val, c in groups.items():
            tot = sum(c.values())
            lab, top = c.most_common(1)[0]
            if n and tot >= min_count and tot / n >= min_support and top / tot >= min_purity and len(groups) > 1:
                out.append({"field": f, "value": val[:40], "support": round(tot / n, 3), "label": lab,
                            "purity": round(top / tot, 3)})
    return out


def report(data_source: str = "", dataset_id: int | None = None) -> dict:
    where, args = ("WHERE data_source=?", (data_source,)) if data_source else ("", ())
    issues: list[dict] = []
    status = {r["status"]: r["n"] for r in db.q(f"SELECT status, COUNT(*) n FROM ingest_records {where} GROUP BY status", args)}
    rejects = Counter()
    for r in db.q("SELECT j.errors FROM ingest_rejects j JOIN ingest_batches b ON b.id=j.batch_id"
                  + (" WHERE b.data_source=?" if data_source else ""), args):
        for e in json.loads(r["errors"] or "[]"):
            rejects[str(e)[:40]] += 1
    valid = db.q(f"SELECT id,text,context,edits,reason,scene,data_source,source_label,reported_at,simhash,content_key "
                 f"FROM ingest_records WHERE status='valid' {'AND data_source=?' if data_source else ''}", args)

    residual = []
    for r in valid:
        blob = "\n".join([r["text"], r["reason"] or "", *json.loads(r["edits"] or "[]"),
                          *(c.get("text", "") for c in json.loads(r["context"] or "[]"))])
        if privacy.residual(blob):
            residual.append(r["id"])
    if residual:
        issues.append({"severity": "high", "issue": f"{len(residual)} 条有效样本复查仍含个人信息", "records": residual[:20]})

    finals = {r["id"]: sample_labels.state(r["id"]) for r in valid}
    by_key: dict[str, set] = {}
    for r in valid:
        f = finals[r["id"]]["final"]
        if f:
            by_key.setdefault(r["content_key"], set()).add(f)
    text_groups = Counter(datasets.group_key(r["text"]) for r in valid)
    same_text = sum(n for n in text_groups.values() if n > 1)
    if same_text:
        issues.append({"severity": "low", "issue": f"{same_text} 条样本与其他样本的被举报文本相同（上下文不同）；"
                                                   "数据集按文本分组划分，不会跨划分泄漏，但会放大这些文本的权重"})
    near = _near_pairs(valid)
    near_conflicts = [(a, b) for a, b in near if finals[a]["final"] and finals[b]["final"] and finals[a]["final"] != finals[b]["final"]]
    if near_conflicts:
        issues.append({"severity": "medium", "issue": f"{len(near_conflicts)} 对近似重复样本人工结论不一致，建议复核",
                       "pairs": near_conflicts[:20]})

    lab_status = Counter(finals[r["id"]]["status"] for r in valid)
    agree = sample_labels.agreement(data_source)
    if agree["kappa"] is not None and agree["kappa"] < 0.6:
        issues.append({"severity": "medium", "issue": f"双人标注 kappa={agree['kappa']}，低于 0.6，标注口径需要对齐"})
    if lab_status.get("disputed"):
        issues.append({"severity": "low", "issue": f"{lab_status['disputed']} 条待仲裁"})

    src_pairs = [(r["source_label"], finals[r["id"]]["final"]) for r in valid if r["source_label"] and finals[r["id"]]["final"]]
    src_agree = round(sum(a == b for a, b in src_pairs) / len(src_pairs), 3) if src_pairs else None

    labeled = [{"label": finals[r["id"]]["final"], "scene": r["scene"], "source_label": r["source_label"]}
               for r in valid if finals[r["id"]]["final"]]
    dist = {"label": dict(Counter(x["label"] for x in labeled)), "scene": dict(Counter(r["scene"] or "未分场景" for r in valid)),
            "data_source": dict(Counter(r["data_source"] for r in valid)),
            "month": dict(sorted(Counter((r["reported_at"] or "")[:7] for r in valid).items()))}
    leaks = field_leaks(labeled, ["scene", "source_label"])
    for lk in leaks:
        if lk["field"] != "source_label":
            issues.append({"severity": "low", "issue": f"字段 {lk['field']}={lk['value']} 几乎决定标签（{lk['label']}，纯度 {lk['purity']}）",
                           "detail": lk})

    out = {"scope": {"data_source": data_source or "全部", "dataset_id": dataset_id},
           "ingest": {"status": status, "rejected": sum(rejects.values()), "reject_reasons": dict(rejects.most_common(10))},
           "duplicates": {"exact": status.get("duplicate", 0), "same_text": same_text, "near_pairs": len(near), "near_label_conflicts": len(near_conflicts)},
           "labels": {"status": dict(lab_status), **agree, "source_label_agreement": src_agree},
           "distribution": dist, "field_leaks": leaks}
    if dataset_id:
        out["dataset"] = dataset_report(dataset_id)
        issues.extend(out["dataset"]["issues"])
    out["issues"] = sorted(issues, key=lambda i: {"high": 0, "medium": 1, "low": 2}[i["severity"]])
    return out


def dataset_report(did: int) -> dict:
    d = datasets.get(did)
    if not d:
        raise ValueError("数据集不存在")
    rows = datasets.items(did)
    issues = []
    groups: dict[str, set] = {}
    for r in rows:
        if r["split"] != "excluded":
            groups.setdefault(r["text_hash"], set()).add(r["split"])
    cross = [k for k, s in groups.items() if len(s) > 1]
    if cross:
        issues.append({"severity": "high", "issue": f"{len(cross)} 个文本组跨越多个划分（泄漏）"})
    cutoff = d["params"].get("oot_cutoff") or "9999"
    late_train = [r["record_id"] for r in rows if r["split"] in ("train", "holdout") and r["reported_at"] >= cutoff]
    if late_train:
        issues.append({"severity": "high", "issue": f"{len(late_train)} 条训练/验证样本晚于时间切点"})
    ids = {r["record_id"]: r["split"] for r in rows}
    sim = db.q(f"SELECT id,text,simhash FROM ingest_records WHERE id IN ({','.join(str(int(i)) for i in ids) or '0'})")
    near_cross = [(a, b) for a, b in _near_pairs(sim)
                  if {ids[a], ids[b]} & {"train"} and {ids[a], ids[b]} & {"holdout", "oot"}]
    if near_cross:
        issues.append({"severity": "medium", "issue": f"{len(near_cross)} 对近似重复横跨训练集和测试集，指标可能偏高",
                       "pairs": near_cross[:20]})
    split_stats = d["stats"].get("splits", {})
    for sp in ("holdout", "oot"):
        labs = split_stats.get(sp, {})
        if len(labs) < 2:
            issues.append({"severity": "medium", "issue": f"{sp} 只有一种标签或为空，无法评测"})
    if d["source"] != "verified_real":
        issues.append({"severity": "low", "issue": "合成数据集：只能做工程验证，指标不代表真实业务效果"})
    ver = datasets.verify(did) if d["status"] == "frozen" else {"ok": None}
    if ver["ok"] is False:
        issues.append({"severity": "high", "issue": "数据集内容与冻结哈希不一致"})
    return {"id": did, "name": d["name"], "version": d["version"], "status": d["status"], "source": d["source"],
            "splits": split_stats, "cross_split_groups": len(cross), "late_train": len(late_train),
            "near_cross_split": len(near_cross), "hash_ok": ver["ok"], "issues": issues}
