"""V2 No.008：向量知识库的后台治理 —— 检索配置、条目审核、版本快照、检索评测。

已有能力（vectors.py）保持不变：5 个库（违规 / 正常 / 疑难 / 申诉 / 政策）、BM25 + 向量 + RRF 混合检索、
线上信号只用可信来源、案件结论撤销后条目失效。本模块补齐：

- 检索配置：每个库一个治理对象（lifecycle kind=kb_config，key=库名），可配 top_k、检索方式、最低相似度、是否参与信号。
  没有生产版本时用 DEFAULTS（与原来的行为完全一致）。线上只读生产版本。
- 条目审核：后台手工新增的条目先进 pending，必须由另一个人审核生效（vectors.set_status 数据层强制）。
- 版本快照：snapshot(kb) 给出库内有效条目的数量与内容哈希；进灰度 / 生产前把快照和检索评测结果写入检查记录，
  能追溯「这个配置是在哪个库版本上评估的」。
- 检索评测：留一法 —— 每个条目当查询（排除同案件来源），相关 = 同标签同场景，算 Recall@K / P@K / MRR / nDCG@K，
  结果存 kb_evals。默认只用可信来源；include_synthetic 只做工程对比，结果标记为合成。
- 相似 ≠ 事实：检索结果只作信号，不作为违规结论。
"""
from __future__ import annotations

import hashlib
import json

from . import db, lifecycle, vectors

DEFAULTS = {"top_k": 3, "mode": "vector", "min_sim": 0.0, "enabled": True}
MODES = ("bm25", "vector", "hybrid")

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_evals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kbs TEXT, config TEXT, k INTEGER, n_queries INTEGER, metrics TEXT,
  synthetic INTEGER DEFAULT 0, snapshot TEXT, created_by TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


def validate(spec: dict, key: str = ""):
    if key and key not in vectors.KBS:
        raise ValueError(f"知识库只能是 {'/'.join(vectors.KBS)}")
    bad = set(spec) - set(DEFAULTS) - {"note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    if "top_k" in spec and not (isinstance(spec["top_k"], int) and 1 <= spec["top_k"] <= 20):
        raise ValueError("top_k 须为 1–20 的整数")
    if "mode" in spec and spec["mode"] not in MODES:
        raise ValueError(f"mode 只能是 {'/'.join(MODES)}")
    if "min_sim" in spec and not (isinstance(spec["min_sim"], (int, float)) and 0 <= spec["min_sim"] < 1):
        raise ValueError("min_sim 须在 [0, 1)")
    if "enabled" in spec and not isinstance(spec["enabled"], bool):
        raise ValueError("enabled 必须是 true / false")


def config(kb: str) -> dict:
    o = lifecycle.active("kb_config", kb)
    return {**DEFAULTS, **({k: v for k, v in o["spec"].items() if k in DEFAULTS} if o else {}), "_version": o["version"] if o else 0}


def snapshot(kb: str) -> dict:
    rows = db.q("SELECT id, ref, label, scene, data_source, text FROM vec_items WHERE kb=? AND status='active' ORDER BY id", (kb,))
    h = hashlib.sha256()
    for r in rows:
        h.update(f"{r['id']}|{r['ref']}|{r['label']}|{r['scene']}|{r['data_source']}|{hashlib.sha1(r['text'].encode()).hexdigest()}\n".encode())
    srcs: dict = {}
    for r in rows:
        srcs[r["data_source"]] = srcs.get(r["data_source"], 0) + 1
    return {"kb": kb, "n": len(rows), "sha256": h.hexdigest(), "by_source": srcs, "at": db.now()}


def retrieval_eval(cfg: dict | None = None, k: int = 5, actor: str = "system", include_synthetic: bool = False,
                   kbs: tuple = ("violation", "normal"), limit: int = 400) -> dict:
    cfg = {**DEFAULTS, **(cfg or {})}
    sources = vectors.DATA_SOURCES if include_synthetic else vectors.TRUSTED_SOURCES
    items = db.q(f"""SELECT id, kb, text, label, scene, source_case, data_source FROM vec_items
                     WHERE kb IN ({','.join('?' * len(kbs))}) AND status='active' AND label!=''
                       AND data_source IN ({','.join('?' * len(sources))}) ORDER BY id DESC LIMIT ?""",
                 (*kbs, *sources, limit))
    if len(items) < 2:
        raise ValueError("可评测的条目不足（至少 2 条有标签的有效条目）")
    ranked, tot = [], []
    for q in items:
        hits = [h for h in vectors.search(q["text"], kbs, k=max(k, 20), mode=cfg["mode"], sources=tuple(sources))
                if h["id"] != q["id"] and (not q["source_case"] or h["source_case"] != q["source_case"])]
        hits = [h for h in hits if (h["cosine"] if cfg["mode"] == "vector" else h["score"]) >= cfg["min_sim"]]
        ranked.append([int(h["label"] == q["label"] and (h["scene"] or "") == (q["scene"] or "")) for h in hits])
        tot.append(sum(1 for x in items if x["id"] != q["id"] and x["label"] == q["label"] and (x["scene"] or "") == (q["scene"] or "")
                       and (not q["source_case"] or x["source_case"] != q["source_case"])))
    metrics = vectors.ir_metrics(ranked, tot, k)
    synthetic = any(i["data_source"] not in vectors.TRUSTED_SOURCES for i in items)
    snaps = {kb: snapshot(kb) for kb in kbs}
    eid = db.x("""INSERT INTO kb_evals(kbs,config,k,n_queries,metrics,synthetic,snapshot,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
               (",".join(kbs), json.dumps(cfg, ensure_ascii=False), k, len(items), json.dumps(metrics), int(synthetic),
                json.dumps(snaps, ensure_ascii=False), actor, db.now()))
    return {"id": eid, "k": k, "n_queries": len(items), "metrics": metrics, "synthetic": synthetic, "config": cfg, "snapshot": snaps,
            "note": "相关 = 同标签同场景；留一法且排除同一案件来源。" + ("含合成条目，只做工程对比。" if synthetic else "")}


def evals(limit: int = 50) -> list[dict]:
    rows = db.q("SELECT * FROM kb_evals ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["config"], r["metrics"], r["snapshot"] = json.loads(r["config"]), json.loads(r["metrics"]), json.loads(r["snapshot"])
    return rows


def _check(o: dict) -> list[str]:
    if o.get("_to") not in ("canary", "production"):
        return []
    snap = snapshot(o["key"])
    res = None
    if o["key"] in ("violation", "normal"):
        try:
            res = retrieval_eval(o["spec"], k=int(o["spec"].get("top_k") or DEFAULTS["top_k"]), actor="system:release-check",
                                 kbs=("violation", "normal"))
        except ValueError as e:
            res = {"error": str(e)}
    db.x("UPDATE gov_objects SET checks=? WHERE id=?",
         (json.dumps({**(o.get("checks") or {}), "snapshot": snap, "retrieval_eval": res}, ensure_ascii=False, default=str), o["id"]))
    return []


def overview() -> list[dict]:
    out = []
    stats = vectors.stats()
    for kb in vectors.KBS:
        c = config(kb)
        out.append({"kb": kb, "config": c, "snapshot": snapshot(kb),
                    "pending": db.one("SELECT COUNT(*) n FROM vec_items WHERE kb=? AND status='pending'", (kb,))["n"],
                    "stats": [s for s in stats if s["kb"] == kb]})
    return out


lifecycle.register_validator("kb_config", validate)
lifecycle.register_check("kb_config", _check)
