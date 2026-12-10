"""A/B 评测的每案耗时、token 和金额（事后从评测库算，不用重跑）。

用法（在 server/ 目录下）：
  python -m tools.ab_cost eval-out/full1 --price-in 2 --price-out 8
价格是每百万 token 的单价（元），不填就用 server/.env 里的 LLM_PRICE_IN / LLM_PRICE_OUT。
输出 eval-out/full1/cost.csv（每案一行）并在屏幕上打印汇总。
说明：按输入、输出 token 计价，没有区分缓存命中（命中部分实际更便宜，所以这是偏高的估算）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import statistics
from pathlib import Path

PURPOSES = {"a": "investigate", "b": "investigate_b"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--price-in", type=float, default=None)
    ap.add_argument("--price-out", type=float, default=None)
    args = ap.parse_args()
    if args.price_in is None or args.price_out is None:
        try:
            from dotenv import dotenv_values
            env = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
        except ImportError:
            env = {}
        pin = args.price_in if args.price_in is not None else float(env.get("LLM_PRICE_IN") or os.getenv("LLM_PRICE_IN") or 0)
        pout = args.price_out if args.price_out is not None else float(env.get("LLM_PRICE_OUT") or os.getenv("LLM_PRICE_OUT") or 0)
    else:
        pin, pout = args.price_in, args.price_out
    out = Path(args.out)
    rows = {}
    for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            rows[r["case_id"]] = r
    db = sqlite3.connect(f"file:{out / 'db' / 'complaint.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    table = []
    for cid, r in sorted(rows.items()):
        if r.get("error") or not r.get("cid"):
            continue
        c = db.execute("SELECT no FROM cases WHERE id=?", (r["cid"],)).fetchone()
        if not c:
            continue
        rec = {"case_id": cid, "category": r.get("category"), "difficulty": r.get("difficulty"), "seconds_total": r.get("seconds")}
        for k, p in PURPOSES.items():
            s = db.execute("""SELECT COUNT(*) calls, COALESCE(SUM(prompt_tokens),0) tin, COALESCE(SUM(completion_tokens),0) tout,
                              COALESCE(SUM(latency_ms),0) ms FROM llm_calls WHERE ref=? AND purpose=?""", (c["no"], p)).fetchone()
            rec.update({f"{k}_calls": s["calls"], f"{k}_in": s["tin"], f"{k}_out": s["tout"],
                        f"{k}_model_seconds": round(s["ms"] / 1000, 1),
                        f"{k}_cost": round((s["tin"] * pin + s["tout"] * pout) / 1e6, 5)})
        table.append(rec)
    if not table:
        raise SystemExit("没有可统计的案件")
    with open(out / "cost.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(table[0]))
        w.writeheader()
        w.writerows(table)
    n = len(table)
    print(f"案件 {n} 条　单价：输入 {pin}/百万，输出 {pout}/百万" + ("（未设置单价，金额为 0）" if not (pin or pout) else ""))
    for k, name in (("a", "A 研判"), ("b", "B 调查")):
        tin, tout = sum(x[f"{k}_in"] for x in table), sum(x[f"{k}_out"] for x in table)
        cost = sum(x[f"{k}_cost"] for x in table)
        secs = [x[f"{k}_model_seconds"] for x in table if x[f"{k}_calls"]]
        print(f"{name}：输入 {tin:,} + 输出 {tout:,} tokens，金额 {cost:.2f}，每案 {cost / n:.4f}；"
              f"模型耗时中位数 {statistics.median(secs) if secs else 0} 秒，平均调用 {sum(x[f'{k}_calls'] for x in table) / n:.1f} 次")
    print(f"明细：{out / 'cost.csv'}")


if __name__ == "__main__":
    main()
