"""Synthetic multi-tenant SQLite write and retrieval benchmark (isolated temp database)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import statistics
import tempfile
import time


def summary(values):
    times = sorted(values)
    return {"n": len(times), "p50_ms": round(statistics.median(times) * 1000, 2),
            "p95_ms": round(times[math.ceil(len(times) * .95) - 1] * 1000, 2)}


def run(tenants, rows, iterations):
    with tempfile.TemporaryDirectory(prefix="complaint-benchmark-") as directory:
        os.environ.update(DATA_DIR=directory, APP_ENV="test", DEMO_MODE="0", SCHEDULER_ENABLED="0",
                          LLM_API_KEY="", DEEPSEEK_API_KEY="", WX_APPID="", WX_SECRET="", ADMIN_TOKEN="bench-local-only")
        from server.app import db, vectors
        scopes = [f"tenant-{i:02d}" for i in range(tenants)]
        try:
            for platform in scopes:
                with db.transaction():
                    for i in range(rows):
                        vectors.add("normal", f"合成测试记录 {i} 平台治理业务与售后反馈 {i % 37}",
                                    ref=f"{platform}-{i}", data_source="synthetic", platform=platform)
            def workload(platform):
                reads, writes = [], []
                for i in range(iterations):
                    start = time.perf_counter()
                    db.x("INSERT INTO bench_writes(platform,ordinal) VALUES(?,?)", (platform, i))
                    writes.append(time.perf_counter() - start)
                    start = time.perf_counter()
                    hits = vectors.search(f"售后反馈 {i}", ["normal"], 5, platform=platform)
                    reads.append(time.perf_counter() - start)
                    assert len(hits) == min(5, rows) and all(row["platform_id"] == platform for row in hits)
                return reads, writes
            db.x("CREATE TABLE bench_writes(platform TEXT, ordinal INTEGER, PRIMARY KEY(platform,ordinal))")
            for platform in scopes:
                vectors.search("售后反馈", ["normal"], 5, platform=platform)
            start = time.perf_counter()
            with ThreadPoolExecutor(max_workers=tenants) as pool:
                results = list(pool.map(workload, scopes))
            took = time.perf_counter() - start
            assert db.one("SELECT COUNT(*) n FROM bench_writes")["n"] == tenants * iterations
            return {"synthetic": True, "tenant_count": tenants, "vectors_per_tenant": rows,
                    "retrieval": summary([x for reads, _ in results for x in reads]),
                    "write": summary([x for _, writes in results for x in writes]),
                    "pairs_per_second": round(tenants * iterations / took, 1)}
        finally:
            db._db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenants", type=int, choices=range(1, 17), default=8)
    parser.add_argument("--rows-per-tenant", type=int, default=1250)
    parser.add_argument("--iterations", type=int, default=20)
    args = parser.parse_args()
    if not 5 <= args.rows_per_tenant <= 5000 or not 1 <= args.iterations <= 100:
        parser.error("rows per tenant must be 5–5000 and iterations must be 1–100")
    print(json.dumps(run(args.tenants, args.rows_per_tenant, args.iterations), indent=2))


if __name__ == "__main__":
    main()
