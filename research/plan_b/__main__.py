"""Offline CLI. No network, credentials, database or production imports."""
import argparse
import json
from pathlib import Path
from .adaptive import Limits, investigate_event
from .contracts import Scope, Snapshot
from .engine import investigate


def read_json(path):
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("input exceeds 16 MiB")
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--all-fail", action="store_true")
    mode.add_argument("--snapshot", type=Path)
    mode.add_argument("--event", type=Path, help="run the adaptive offline investigator")
    mode.add_argument("--adaptive-demo", action="store_true")
    mode.add_argument("--reasoning-demo", action="store_true")
    mode.add_argument("--evaluate", action="store_true")
    mode.add_argument("--evaluate-cognition", action="store_true")
    mode.add_argument("--cognitive-demo", action="store_true")
    p.add_argument("--scope", type=Path, help="authorized offline scope for --event")
    p.add_argument("--journal", type=Path, help="append a sanitized review version to a local SQLite journal")
    p.add_argument("--proposals", type=Path, help="replay structured proposals with evidence references")
    p.add_argument("--max-ops", type=int)
    p.add_argument("--min-rows", type=int, default=20)
    p.add_argument("--min-group", type=int, default=5)
    p.add_argument("--min-effect", type=float, default=0.20)
    args = p.parse_args()
    if bool(args.scope) != bool(args.event):
        p.error("--event requires a separate --scope file")
    if (args.journal or args.proposals) and not args.event:
        p.error("--journal and --proposals require --event")
    if args.evaluate_cognition or args.cognitive_demo:
        from .cognition import investigate_cognitively
        from .cognitive_evaluate import LIMITS, evaluate, observation_planner
        from .cognitive_world import DEVELOPMENT, world
        if args.evaluate_cognition:
            result = evaluate()
        else:
            case = world(*DEVELOPMENT[-1])
            result = investigate_cognitively(case.payload, case.grant, observation_planner,
                                             tools=case.tools, limits=LIMITS)
            result["planner_source"] = "offline_feedback_simulator"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.reasoning_demo:
        from .model_demo import demo
        print(json.dumps(demo(), ensure_ascii=False, indent=2))
        return
    if args.evaluate or args.adaptive_demo or args.event:
        from .evaluate import evaluate, synthetic_case
        default_ops = 85 if args.evaluate else 40
        limits = Limits(operations=default_ops if args.max_ops is None else args.max_ops,
                        min_entities=args.min_rows, min_support=args.min_group,
                        min_effect=args.min_effect)
        if args.evaluate:
            result = evaluate(limits)
        elif args.adaptive_demo:
            case = synthetic_case("mixture", 17)
            result = investigate_event(case.payload, case.scope, limits=limits, hints=("hint",))
        else:
            payload, scope = read_json(args.event), Scope(**read_json(args.scope))
            replay = read_json(args.proposals) if args.proposals else ()
            if not isinstance(replay, (list, tuple)):
                p.error("the proposals file must contain an array")
            result = investigate_event(payload, scope, limits=limits, replay=replay)
            if args.journal:
                from .journal import record_report
                result["journal"] = record_report(args.journal, Snapshot.load(payload, scope), result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    hints = []
    if args.snapshot:
        snapshot = read_json(args.snapshot)
    else:
        from .test_engine import fixture
        snapshot = fixture(replicate=not args.all_fail)
        hints = [{"fields": ["bait"], "values": ["hot"]}]
    print(json.dumps(investigate(snapshot, max_ops=40 if args.max_ops is None else args.max_ops,
                                 min_rows=args.min_rows, min_group=args.min_group,
                                 min_effect=args.min_effect, hints=hints), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
