"""Offline CLI. No network, credentials, database or production imports."""
import argparse
import json
from pathlib import Path
from .engine import investigate


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--all-fail", action="store_true")
    mode.add_argument("--snapshot", type=Path)
    p.add_argument("--max-ops", type=int, default=40)
    p.add_argument("--min-rows", type=int, default=20)
    p.add_argument("--min-group", type=int, default=5)
    p.add_argument("--min-effect", type=float, default=0.20)
    args = p.parse_args()
    hints = []
    if args.snapshot:
        if args.snapshot.stat().st_size > 16 * 1024 * 1024:
            p.error("snapshot exceeds 16 MiB")
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    else:
        from .test_engine import fixture
        snapshot = fixture(replicate=not args.all_fail)
        hints = [{"fields": ["bait"], "values": ["hot"]}]
    print(json.dumps(investigate(snapshot, max_ops=args.max_ops,
                                 min_rows=args.min_rows, min_group=args.min_group,
                                 min_effect=args.min_effect, hints=hints), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
