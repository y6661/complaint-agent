"""内容模型新旧对照（V1.1）：纯 Python 基线 vs scikit-learn vs scikit-learn + 句向量。

同一份样本、同一划分（tools.train_content.load：按标准化文本分组，train / calib / holdout），同一选阈值规则
（校准集上精确率 ≥ 0.9 的最低阈值；找不到则该后端不出阈值，误杀/漏放按阈值 1.01 计）。
每个后端在独立子进程里训练和评估，内存数字互不干扰。不调用任何 LLM。

报告：
- 总体（any 头）：AUC、ECE、精确率、召回率、误杀率、漏放率
- 各场景：holdout 按场景切开，用 any 头算召回率（漏放率 = 1-召回）和误杀率；场景头自身的 AUC
- 性能：单条推理 p50 / p95（毫秒）、批量吞吐、训练耗时、进程峰值内存（工作集）、模型文件大小

用法（server 目录）：
  .venv\\Scripts\\python -m tools.compare_content data/samples/samples.jsonl --embedder models/embedder/bge-small-zh-v1.5 --out 报告.md
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TH_PRECISION = 0.9


def peak_rss_mb() -> float | None:
    """当前进程峰值工作集（Windows）；其他系统用 resource。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            c = PMC()
            c.cb = ctypes.sizeof(PMC)
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = wintypes.HANDLE
            k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            if not k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return None
            return round(c.PeakWorkingSetSize / 2 ** 20, 1)
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:  # noqa: BLE001
        return None


def run_one(path: str, backend: str) -> dict:
    """子进程里执行：训练 + 评估一个后端，返回 JSON。"""
    os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="cmp-content-")
    from app import ml
    from tools.train_content import lab, load
    _, rows, train, calib, hold, heads = load(path)
    t0 = time.perf_counter()
    if backend == "py":
        m = ml.ContentModel()
    else:
        m = ml.SkContentModel(use_emb=backend == "sk-emb")
    m.fit([r["text"] for r in train], [lab(r) for r in train], heads, calib=([r["text"] for r in calib], [lab(r) for r in calib]))
    train_s = time.perf_counter() - t0
    pm = getattr(m, "predict_many", None) or (lambda ts: [m.predict(t) for t in ts])
    pc = pm([r["text"] for r in calib])
    t1 = time.perf_counter()
    ph = pm([r["text"] for r in hold])
    batch_s = time.perf_counter() - t1
    lat = []
    for r in hold[:200]:
        s = time.perf_counter()
        m.predict(r["text"])
        lat.append((time.perf_counter() - s) * 1000)
    lat.sort()
    out = {"backend": backend, "n_train": len(train), "n_calib": len(calib), "n_holdout": len(hold), "train_s": round(train_s, 2),
           "p50_ms": round(lat[len(lat) // 2], 2), "p95_ms": round(lat[int(len(lat) * 0.95) - 1], 2),
           "throughput_per_s": round(len(hold) / batch_s, 1) if batch_s else None, "heads": {}, "scenes": {}}
    for h in heads:
        th = ml.pick_threshold([p[h] for p in pc], [int(h in lab(r)) for r in calib], TH_PRECISION)
        hs, hy = [p[h] for p in ph], [int(h in lab(r)) for r in hold]
        neg = [s for s, y in zip(hs, hy) if not y]
        pos = [s for s, y in zip(hs, hy) if y]
        out["heads"][h] = {"auc": ml.auc(hs, hy), "ece": ml.ece(hs, hy), "pos": sum(hy), **ml.pr_at(hs, hy, th), "threshold": th,
                           "false_kill": round(sum(s >= th for s in neg) / len(neg), 4) if neg else None,
                           "miss": round(sum(s < th for s in pos) / len(pos), 4) if pos else None}
    th = out["heads"]["any"]["threshold"]
    for sc in sorted({r["scene"] for r in hold}):
        idx = [i for i, r in enumerate(hold) if r["scene"] == sc]
        s_ = [ph[i]["any"] for i in idx]
        y_ = [int(hold[i]["label"] == "violation") for i in idx]
        neg = [s for s, y in zip(s_, y_) if not y]
        pos = [s for s, y in zip(s_, y_) if y]
        out["scenes"][sc] = {"n": len(idx), "pos": sum(y_), "auc_any": ml.auc(s_, y_),
                             "recall": round(sum(s >= th for s in pos) / len(pos), 4) if pos else None,
                             "miss": round(sum(s < th for s in pos) / len(pos), 4) if pos else None,
                             "false_kill": round(sum(s >= th for s in neg) / len(neg), 4) if neg else None}
    d = Path(tempfile.mkdtemp(prefix="cmp-size-"))
    (d / "model.json").write_text(json.dumps(m.dump(), ensure_ascii=False), encoding="utf-8")
    if hasattr(m, "save_bin"):
        m.save_bin(d)
    out["model_mb"] = round(sum(f.stat().st_size for f in d.iterdir()) / 2 ** 20, 2)
    if backend == "sk-emb":
        emb_dir = Path(os.environ["EMBEDDER"][3:])
        if not emb_dir.is_absolute():
            emb_dir = Path(__file__).resolve().parent.parent / "data" / emb_dir
        out["embedder_mb"] = round(sum(f.stat().st_size for f in emb_dir.rglob("*") if f.is_file()) / 2 ** 20, 1)
    out["peak_rss_mb"] = peak_rss_mb()
    out["libs"] = ml.backends()
    return out


def f(x, pct=False):
    if x is None:
        return "-"
    return f"{x * 100:.1f}%" if pct else str(x)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--embedder", default="models/embedder/bge-small-zh-v1.5")
    ap.add_argument("--backends", default="py,sk,sk-emb")
    ap.add_argument("--one", default="", help=argparse.SUPPRESS)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.one:
        print("@@JSON@@" + json.dumps(run_one(a.path, a.one), ensure_ascii=False))
        return
    res = []
    for be in a.backends.split(","):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        if be == "sk-emb":
            env["EMBEDDER"] = "st:" + a.embedder
        p = subprocess.run([sys.executable, "-m", "tools.compare_content", a.path, "--one", be], capture_output=True, text=True,
                           encoding="utf-8", env=env, cwd=str(Path(__file__).resolve().parent.parent))
        line = next((x for x in p.stdout.splitlines() if x.startswith("@@JSON@@")), None)
        if not line:
            print(f"{be} 失败：\n{p.stderr[-2000:]}")
            continue
        res.append(json.loads(line[8:]))
    names = {"py": "纯 Python（基线）", "sk": "scikit-learn", "sk-emb": "sklearn + 句向量"}
    r0 = res[0]
    L = ["# 内容模型新旧对照", "",
         f"同一样本、同一划分（按标准化文本分组）：训练 {r0['n_train']} / 校准 {r0['n_calib']} / 验证 {r0['n_holdout']}。"
         f"阈值在校准集上按精确率 ≥ {TH_PRECISION} 选，各后端规则一致。数据全部是合成样本，只能比较相对高低，**不代表线上效果，也不说明任何模型达到上线标准**。", "",
         "## 总体（any 头，验证集）", "",
         "| 后端 | AUC | ECE | 阈值 | 精确率 | 召回率 | 误杀率 | 漏放率 |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in res:
        h = r["heads"]["any"]
        L.append(f"| {names[r['backend']]} | {f(h['auc'])} | {f(h['ece'])} | {h['threshold']} | {f(h['precision'], 1)} | {f(h['recall'], 1)} | "
                 f"{f(h['false_kill'], 1)} | {f(h['miss'], 1)} |")
    L += ["", "## 各场景（验证集按场景切开，any 头同一阈值）", "",
          "| 场景 | 条数/违规 | " + " | ".join(f"{names[r['backend']]} AUC / 漏放 / 误杀" for r in res) + " |",
          "|---|---:|" + "---:|" * len(res)]
    for sc in r0["scenes"]:
        s0 = r0["scenes"][sc]
        cells = []
        for r in res:
            s = r["scenes"].get(sc, {})
            cells.append(f"{f(s.get('auc_any'))} / {f(s.get('miss'), 1)} / {f(s.get('false_kill'), 1)}")
        L.append(f"| {sc} | {s0['n']}/{s0['pos']} | " + " | ".join(cells) + " |")
    L += ["", "## 场景头自身 AUC（正样本少，仅供参考）", "", "| 头 | 正例 | " + " | ".join(names[r["backend"]] for r in res) + " |",
          "|---|---:|" + "---:|" * len(res)]
    for h in r0["heads"]:
        if h == "any":
            continue
        L.append(f"| {h} | {r0['heads'][h]['pos']} | " + " | ".join(f(r["heads"].get(h, {}).get("auc")) for r in res) + " |")
    L += ["", "## 性能与资源（本机 Windows，CPU，单进程）", "",
          "| 后端 | 单条 p50 ms | 单条 p95 ms | 批量吞吐 条/秒 | 训练耗时 s | 进程峰值内存 MB | 模型文件 MB | 额外依赖 |",
          "|---|---:|---:|---:|---:|---:|---:|---|"]
    for r in res:
        dep = {"py": "无", "sk": f"scikit-learn {r['libs'].get('sklearn')}",
               "sk-emb": f"+ torch、sentence-transformers {r['libs'].get('sentence_transformers')}、句向量模型 {r.get('embedder_mb', '-')} MB"}[r["backend"]]
        L.append(f"| {names[r['backend']]} | {r['p50_ms']} | {r['p95_ms']} | {r['throughput_per_s']} | {r['train_s']} | {r['peak_rss_mb']} | "
                 f"{r['model_mb']} | {dep} |")
    L += ["", "误杀率 = 正常样本里分数 ≥ 阈值的比例；漏放率 = 违规样本里分数 < 阈值的比例。",
          "纯 Python 版保留为可回滚基线：模型注册表里旧版本仍在，`/admin/api/models/content/rollback` 或把新版本改回 shadow 即可。"]
    md = "\n".join(L)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
