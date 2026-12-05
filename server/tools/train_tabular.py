"""训练行为模型（behavior）和恶意举报模型（report）（V1.1）。纯 Python 逻辑回归 与 LightGBM 用同一数据、同一划分对照。

## 数据来源（--source）

- db（默认，唯一能用于上线评估的来源）：本系统数据库里 **人工定案** 的真实举报案件（decided_by=staff:*，data_source≠synthetic）。
  - behavior 标签：被举报人这次是否被确认违规（executed/upheld = 1；人工驳回 dismissed = 0）。
  - report 标签：这次举报是否被人工标为恶意举报（审计里「不予处罚」且 malicious=true = 1；其余人工定案 = 0）。
  - 特征：案件处理时 prescreen 保存的特征快照。行为特征以被举报内容发布时间为参照，举报人特征以举报提交时间为参照
    （features.py 保证只看参照时间之前的数据，V1.1 已修复举报人特征的时间穿越）。
- synthetic-demo：按下面写明的生成规则造的模拟数据，**只用来验证训练/评估/登记流程能跑通**，登记为 synthetic_only，系统拒绝上线。

## 泄漏检查（训练前强制，任何一项不通过就停止）

1. 黑名单：ml.LEAKY 里的字段（违规史、当前账号状态、封禁后发帖等与标签同源的字段）不能作为特征。
2. 单字段纯度扫描：任一特征用一个阈值就能把 ≥5% 的样本以 ≥95% 纯度分到某个标签 → 判为疑似泄漏，报告并停止（--allow-leak 可跳过，仅限排查）。
3. 时间检查（db 来源）：特征快照时间必须不晚于标签产生时间（案件定案时间）。
4. 划分：按被举报人（behavior）/ 举报人（report）分组，同一账号不会同时出现在训练集和验证集。

用法（server 目录）：
  .venv\\Scripts\\python -m tools.train_tabular --model behavior [--source db|synthetic-demo] [--no-register] [--out 报告.md]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
import tracemalloc
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db, labels, ml, rules  # noqa: E402,F401  (labels 导入时补 cases.data_source 列)
from tests.data_quality import leak_scan  # noqa: E402

FEATURES = {"behavior": ml.BEHAVIOR_FEATURES, "report": ml.REPORT_FEATURES}
GROUP_KEY = {"behavior": "accused", "report": "reporter"}


# ---------------- 数据 ----------------
def from_db(model: str) -> list[dict]:
    rows = []
    for c in db.q("""SELECT id, accused, reporter, status, decided_by, prescreen, updated_at, created_at, data_source FROM cases
                     WHERE kind='report' AND decided_by LIKE 'staff:%' AND COALESCE(data_source,'real')!='synthetic'
                     AND status IN ('executed','upheld','dismissed')"""):
        pre = json.loads(c["prescreen"] or "{}")
        f = pre.get("features") or {}
        if not f:
            continue
        if model == "behavior":
            y = int(c["status"] in ("executed", "upheld"))
        else:
            y = int(bool(db.one("""SELECT id FROM audit WHERE case_id=? AND action='不予处罚' AND detail LIKE '%"malicious": true%'""",
                                (c["id"],))))
        rows.append({**{k: f.get(k) for k in FEATURES[model]}, "label": y, "accused": c["accused"], "reporter": c["reporter"],
                     "_feature_time": pre.get("at") or c["created_at"], "_label_time": c["updated_at"]})
    return rows


def synthetic_demo(model: str, n: int = 1200, seed: int = 11) -> list[dict]:
    """生成规则（写明，便于审查）：
    behavior：违规账号（约 30%）更新、短时间发帖多、跨版块多、重复率高、外链多、私信对象多；正常账号相反；两类分布有重叠并加 15% 标签噪声。
    report：恶意举报人（约 20%）有效率低、24h 举报多、举报对象集中、信用低；同样有重叠和噪声。"""
    rnd = random.Random(seed)
    rows = []
    users = [f"u{i}" for i in range(n // 3)]
    for i in range(n):
        u = rnd.choice(users)
        bad = int(hashlib.md5(u.encode()).digest()[0] < (77 if model == "behavior" else 51))  # 按账号固定：同一账号同一类
        y = bad if rnd.random() > 0.15 else 1 - bad
        g = lambda lo, hi: rnd.uniform(lo, hi)  # noqa: E731
        if model == "behavior":
            r = {"acct_age_days": int(g(0, 60) if bad else g(10, 1500)), "posts_5m": int(g(0, 6) if bad else g(0, 2)),
                 "posts_1h": int(g(2, 30) if bad else g(0, 8)), "posts_24h": int(g(5, 80) if bad else g(0, 20)),
                 "posts_7d": int(g(10, 200) if bad else g(0, 60)), "boards_24h": int(g(1, 8) if bad else g(1, 3)),
                 "dup_rate_24h": round(g(0.1, 0.9) if bad else g(0, 0.4), 2), "ext_link_posts_7d": int(g(0, 20) if bad else g(0, 3)),
                 "burst_ratio_24h": round(g(1, 10) if bad else g(0, 3), 2), "dm_targets_7d": int(g(0, 40) if bad else g(0, 8)),
                 "entity_shared_accounts": int(g(0, 6) if bad else g(0, 1.5)), "repeat_posts": int(g(0, 8) if bad else g(0, 2)),
                 "has_contact": rnd.random() < (0.6 if bad else 0.15)}
            if rnd.random() < 0.1:
                r["acct_age_days"] = None  # 缺失值
        else:
            r = {"reporter_reports_24h": int(g(2, 40) if bad else g(0, 6)), "reporter_valid_rate": round(g(0, 0.5) if bad else g(0.3, 1), 2),
                 "reporter_malicious": int(g(0, 4) if bad else g(0, 1.2)), "reporter_target_concentration": round(g(0.5, 1) if bad else g(0, 0.7), 2),
                 "reporter_credibility": int(g(5, 60) if bad else g(30, 100)), "distinct_reporters_24h": int(g(1, 12) if bad else g(1, 5)),
                 "cluster_low_cred_ratio": round(g(0.3, 1) if bad else g(0, 0.5), 2)}
            if rnd.random() < 0.15:
                r["reporter_valid_rate"] = None
        rows.append({**r, "label": y, "accused": u, "reporter": u, "_feature_time": "", "_label_time": ""})
    return rows


# ---------------- 泄漏检查 ----------------
def leak_checks(model: str, rows: list[dict]) -> dict:
    feats = FEATURES[model]
    out = {"blacklist": sorted(ml.LEAKY & set(feats)), "purity": [], "time_violations": 0}
    scan_rows = [{**{k: (float(r[k]) if isinstance(r.get(k), (int, float, bool)) else None) for k in feats}, "label": r["label"]} for r in rows]
    for k in feats:
        out["purity"] += leak_scan(scan_rows, k, min_support=0.05, min_purity=0.95)
    out["time_violations"] = sum(1 for r in rows if r["_feature_time"] and r["_label_time"] and r["_feature_time"] > r["_label_time"])
    out["passed"] = not out["blacklist"] and not out["purity"] and not out["time_violations"]
    return out


def split(rows: list[dict], key: str) -> tuple[list, list, list]:
    """按账号分组：train 56% / calib 14% / holdout 30%。"""
    def b(v, salt):
        return int(hashlib.sha1(f"{salt}|{v}".encode()).hexdigest(), 16) % 100
    tr, ca, ho = [], [], []
    for r in rows:
        x = b(r[key], "v11-tab")
        (ho if x < 30 else ca if x < 44 else tr).append(r)
    return tr, ca, ho


# ---------------- 评估 ----------------
def evaluate(m, hold: list[dict], th: float) -> dict:
    t0 = time.perf_counter()
    lat = []
    sc = []
    for r in hold:
        s = time.perf_counter()
        sc.append(m.predict(r))
        lat.append((time.perf_counter() - s) * 1000)
    y = [r["label"] for r in hold]
    pr = ml.pr_at(sc, y, th)
    neg = [s for s, t in zip(sc, y) if t == 0]
    pos = [s for s, t in zip(sc, y) if t == 1]
    lat.sort()
    return {"auc": ml.auc(sc, y), "ece": ml.ece(sc, y), "n": len(y), "pos": sum(y), "threshold": th, **pr,
            "false_kill_rate": round(sum(s >= th for s in neg) / len(neg), 4) if neg else None,   # 误杀：正常被判为风险
            "miss_rate": round(sum(s < th for s in pos) / len(pos), 4) if pos else None,           # 漏放：风险未被识别
            "p50_ms": round(lat[len(lat) // 2], 3), "p95_ms": round(lat[int(len(lat) * 0.95) - 1], 3),
            "total_s": round(time.perf_counter() - t0, 3)}


def train_one(backend: str, model: str, tr, ca):
    feats = FEATURES[model]
    tracemalloc.start()
    t0 = time.perf_counter()
    if backend == "lgb":
        m = ml.LgbTabularModel(model, feats).fit(tr, [r["label"] for r in tr], calib=(ca, [r["label"] for r in ca]))
    else:
        m = ml.TabularModel(model, feats).fit(tr, [r["label"] for r in tr])
        m.lr.calibrate([m._x(r) for r in ca], [r["label"] for r in ca])
    secs = time.perf_counter() - t0
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    th = ml.pick_threshold([m.predict(r) for r in ca], [r["label"] for r in ca], 0.9)
    return m, {"train_s": round(secs, 2), "train_peak_mb": round(peak / 2 ** 20, 1), "threshold": th}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=["behavior", "report"], required=True)
    ap.add_argument("--source", choices=["db", "synthetic-demo"], default="db")
    ap.add_argument("--backends", default="py,lgb")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--allow-leak", action="store_true")
    ap.add_argument("--min-rows", type=int, default=200)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    rows = from_db(a.model) if a.source == "db" else synthetic_demo(a.model)
    L = [f"# {a.model} 模型训练报告", "", f"数据来源：{a.source}；样本 {len(rows)}；标签分布 {dict(Counter(r['label'] for r in rows))}"]
    if len(rows) < a.min_rows or len({r['label'] for r in rows}) < 2:
        L += ["", f"**停止：样本不足（需要至少 {a.min_rows} 条且两类都有）。** 真实数据要等人工定案的案件积累起来；"
                  "可先用 --source synthetic-demo 验证流程（结果不能上线）。"]
        print("\n".join(L))
        if a.out:
            Path(a.out).write_text("\n".join(L), encoding="utf-8")
        return
    lk = leak_checks(a.model, rows)
    L += ["", "## 泄漏检查", "", f"- 黑名单字段：{lk['blacklist'] or '无'}",
          f"- 单字段高纯度阈值（≥5% 样本、≥95% 纯度）：{len(lk['purity'])} 条" + "".join(f"\n  - {p['rule']} → {p['label']}（{p['support']} 条，{p['purity']}）" for p in lk['purity']),
          f"- 特征时间晚于标签时间：{lk['time_violations']} 条", f"- 结论：{'通过' if lk['passed'] else '未通过'}"]
    if not lk["passed"] and not a.allow_leak:
        L += ["", "**停止：泄漏检查未通过。**"]
        print("\n".join(L))
        if a.out:
            Path(a.out).write_text("\n".join(L), encoding="utf-8")
        sys.exit(2)
    tr, ca, ho = split(rows, GROUP_KEY[a.model])
    overlap = {r[GROUP_KEY[a.model]] for r in tr} & {r[GROUP_KEY[a.model]] for r in ho}
    L += ["", f"划分：按{GROUP_KEY[a.model]}分组，训练 {len(tr)} / 校准 {len(ca)} / 验证 {len(ho)}；训练与验证账号重叠 {len(overlap)} 个", "",
          "| 后端 | AUC | ECE | 阈值 | 精确率 | 召回率 | 误杀率 | 漏放率 | 单条 p50 ms | 单条 p95 ms | 训练耗时 s | 训练峰值内存 MB |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    synthetic = a.source != "db"
    for be in a.backends.split(","):
        m, info = train_one(be, a.model, tr, ca)
        ev = evaluate(m, ho, info["threshold"])
        L.append(f"| {be} | {ev['auc']} | {ev['ece']} | {ev['threshold']} | {ev['precision']} | {ev['recall']} | {ev['false_kill_rate']} | "
                 f"{ev['miss_rate']} | {ev['p50_ms']} | {ev['p95_ms']} | {info['train_s']} | {info['train_peak_mb']} |")
        if not a.no_register:
            ml.save_model(a.model, m, {"dataset": {"source": a.source, "n": len(rows), "split": f"group-by-{GROUP_KEY[a.model]}"},
                                       "metrics": {"holdout": ev}, "threshold": info["threshold"], "backend": be,
                                       "leak_check": lk, "synthetic_only": synthetic})
    L += ["", "误杀率 = 正常样本里分数 ≥ 阈值的比例；漏放率 = 风险样本里分数 < 阈值的比例。阈值在校准集上按精确率 ≥ 0.9 选。",
          "模型只登记为 shadow；synthetic-demo 来源的版本标记 synthetic_only，系统拒绝上线。"]
    md = "\n".join(L)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
