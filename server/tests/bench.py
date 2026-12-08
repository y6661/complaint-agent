"""无模型性能基准：规则层、特征、检索、内容模型的单次耗时（研判用写死结论，不调用 LLM）。

运行：.venv\\Scripts\\python -m tests.bench
数据放临时目录，不影响 data/。输出 p50 / p95（毫秒）。
"""
import os
import statistics
import tempfile
import time
from unittest.mock import patch


def timeit(fn, n):
    xs = []
    for i in range(n):
        t = time.perf_counter()
        fn(i)
        xs.append((time.perf_counter() - t) * 1000)
    xs.sort()
    return statistics.median(xs), xs[int(len(xs) * 0.95) - 1]


TEXTS = ["加我薇信 abc12345 有优惠", "你这观点我不同意，数据来源不对", "脑子有病吧", "兼职刷单日结 1 3 8 0 0 1 3 8 0 0 0",
         "转发一下：他说「这个链接 xx.top 能领红包」", "楼主说得好"] * 20

TARGETS = ["P1002", "C2002", "C2005", "C2004"]


def run_benchmarks():
    from app import features, rules, textnorm, vectors

    case_ids = []

    def process_report(i):
        case = rules.create_case(f"bench_u{i}", None, TARGETS[i % len(TARGETS)], "举报", None)
        case_ids.append(case["id"])
        rules.process(case["id"])

    out = []
    out.append(("文本标准化 + 实体抽取", timeit(lambda i: textnorm.extract_entities(TEXTS[i % len(TEXTS)]), 300)))
    for i, t in enumerate(TEXTS[:60]):
        vectors.add("violation" if i % 2 else "normal", t + f" #{i}", label="violation" if i % 2 else "no_violation",
                    scene="ad", data_source="synthetic")
    out.append(("混合检索（BM25+向量，60 条库）", timeit(lambda i: vectors.search(TEXTS[i % len(TEXTS)], k=5), 200)))
    out.append(("举报全流程（受理→特征→规则→路由→复核，研判写死）", timeit(process_report, 80)))
    missed = [cid for cid in case_ids if not (rules.get_case(cid)["prescreen"].get("routing") or {}).get("matrix_row")]
    if missed:
        raise RuntimeError(f"融合路由未完成（{len(missed)}/{len(case_ids)} 案件），性能结果无效")
    cid = rules.create_case("bench_x", None, "C2002", "骂人", None, "")["id"]
    case = rules.get_case(cid)
    out.append(("单案特征计算", timeit(lambda i: features.compute(case, rules.load_cfg()), 100)))
    print("| 环节 | p50 ms | p95 ms |\n|---|---:|---:|")
    for name, (p50, p95) in out:
        print(f"| {name} | {p50:.1f} | {p95:.1f} |")


def main():
    fake_verdict = {"decision": "uncertain", "confidence": 0.3, "summary": "bench",
                    "reasoning": "", "evidence": [], "scenario": "abuse"}
    with tempfile.TemporaryDirectory(prefix="complaint-bench-") as data_dir:
        env = {"DATA_DIR": data_dir, "APP_ENV": "test", "DEMO_MODE": "0", "SCHEDULER_ENABLED": "0",
               "LLM_API_KEY": "", "DEEPSEEK_API_KEY": "", "WX_APPID": "", "WX_SECRET": "", "EMBEDDER": "hash"}
        with patch.dict(os.environ, env):
            from app import db, investigator, main as app_main, rules

            if str(app_main.config.DATA_DIR) != data_dir:
                raise RuntimeError("请在独立 Python 进程中运行基准测试")

            try:
                with patch.object(investigator, "investigate", return_value=fake_verdict), \
                     patch.object(rules, "process_async", rules.process):
                    run_benchmarks()
            finally:
                db._db.close()


if __name__ == "__main__":
    main()
