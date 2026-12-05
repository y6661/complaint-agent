"""V2 Batch 2 命令行：导入 → 质量报告 → 生成/冻结/导出数据集 → 同数据集对照评测。

用法（server 目录，APP_ENV=development 或已配好生产变量）：
  .venv\\Scripts\\python -m tools.data_batch2 ingest-file 文件.jsonl --data-source synthetic|real
  .venv\\Scripts\\python -m tools.data_batch2 ingest-mock
  .venv\\Scripts\\python -m tools.data_batch2 quality [--data-source real] [--dataset ID]
  .venv\\Scripts\\python -m tools.data_batch2 dataset-create 名称 --data-source real
  .venv\\Scripts\\python -m tools.data_batch2 dataset-freeze ID
  .venv\\Scripts\\python -m tools.data_batch2 dataset-export ID
  .venv\\Scripts\\python -m tools.data_batch2 evaluate ID --scorer content_lr [--baseline 评测ID]
  .venv\\Scripts\\python -m tools.data_batch2 compare 评测A 评测B

说明：
- 不调用任何大模型接口，不产生费用。
- 真实论坛导出文件必须显式 --data-source real；默认按合成数据处理。
- 评测结果只写记录，不改模型状态；模型生效仍需人工把清单哈希加入 MODEL_APPROVED_MANIFESTS。
- 导出的数据集已脱敏，但仍属业务数据：放在 data/ 下（已 gitignore），不要提交。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import datasets, evaluation, ingest, quality  # noqa: E402

ACTOR = "cli:data_batch2"


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest-file")
    p.add_argument("path")
    p.add_argument("--data-source", default="synthetic", choices=ingest.DATA_SOURCES)
    p.add_argument("--name", default="")
    p.add_argument("--limit", type=int, default=100000)
    sub.add_parser("ingest-mock")
    p = sub.add_parser("quality")
    p.add_argument("--data-source", default="")
    p.add_argument("--dataset", type=int)
    p = sub.add_parser("dataset-create")
    p.add_argument("name")
    p.add_argument("--data-source", default="real", choices=("real", "synthetic"))
    p.add_argument("--scene", action="append")
    p.add_argument("--oot-ratio", type=float, default=0.2)
    p.add_argument("--holdout-ratio", type=float, default=0.2)
    for name in ("dataset-freeze", "dataset-export"):
        sub.add_parser(name).add_argument("id", type=int)
    p = sub.add_parser("evaluate")
    p.add_argument("id", type=int)
    p.add_argument("--scorer", default="content_lr")
    p.add_argument("--baseline", type=int)
    p = sub.add_parser("compare")
    p.add_argument("a", type=int)
    p.add_argument("b", type=int)
    a = ap.parse_args(argv)

    if a.cmd == "ingest-file":
        _print(ingest.run(ingest.FileConnector(a.path, a.data_source, a.name), ACTOR, a.limit))
    elif a.cmd == "ingest-mock":
        _print(ingest.run(ingest.MockConnector(), ACTOR))
    elif a.cmd == "quality":
        _print(quality.report(a.data_source, a.dataset))
    elif a.cmd == "dataset-create":
        _print(datasets.create(a.name, a.data_source, ACTOR, a.scene, a.oot_ratio, a.holdout_ratio))
    elif a.cmd == "dataset-freeze":
        _print(datasets.freeze(a.id, ACTOR))
    elif a.cmd == "dataset-export":
        _print(datasets.export(a.id))
    elif a.cmd == "evaluate":
        e = evaluation.evaluate(a.id, a.scorer, ACTOR, a.baseline)
        e.pop("_model", None)
        _print(e)
    elif a.cmd == "compare":
        _print(evaluation.compare(a.a, a.b))


if __name__ == "__main__":
    main()
