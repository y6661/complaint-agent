"""Reproducible offline experiment on explicitly synthetic, held-out cases."""
from collections import Counter
from dataclasses import dataclass
import json
from math import sqrt
from random import Random
from statistics import median
from time import perf_counter

from .adaptive import Limits, investigate_event
from .contracts import COHORTS, Scope, Snapshot, digest
from .observations import EvidenceLedger, ObservationEngine

ARMS = ("checklist", "fixed_expansion", "dynamic", "full")
# Freeze the split and grouping manifest before comparing arms.
MANIFEST = (
    ("development", "category", 17), ("development", "unknown", 41),
    ("final", "category", 101), ("final", "relation", 173),
    ("final", "numeric", 207), ("final", "temporal", 239),
    ("final", "quality", 263), ("final", "cluster", 301),
    ("final", "mixture", 313), ("final", "wrong_alert", 349),
    ("final", "unknown", 379), ("final", "discovery_only", 411),
    ("final", "reverse", 439), ("final", "unknown", 487),
)


@dataclass(frozen=True)
class Case:
    scope: Scope
    payload: dict
    expected: frozenset


def synthetic_case(kind, seed, *, base_time=1000, count=240):
    event_id = f"synth-{seed}"
    catalog = [
        {"name": "alpha", "kind": "category"}, {"name": "hint", "kind": "category"},
        {"name": "region", "kind": "category"}, {"name": "batch", "kind": "relation"},
        {"name": "latency", "kind": "number"}, {"name": "size", "kind": "number"},
        {"name": "channel", "kind": "category"},
    ]
    scope = Scope("simulation", "synthetic", frozenset(item["name"] for item in catalog), event_id)
    rng = Random(seed)
    windows = {cohort: (base_time + (i % 2) * 80, base_time + (i % 2 + 1) * 80)
               for i, cohort in enumerate(COHORTS)}
    payload = {"event": {"platform_id": scope.platform_id, "event_id": event_id,
                         "metric": "record_count", "baseline": count,
                         "current": count + 5 if kind == "wrong_alert" else count,
                         "windows": windows, "unit": "records"},
               "source_id": scope.source_id, "source_version": "v1", "catalog": catalog,
               "exposure": {part: count * 3 for part in COHORTS}, "cohorts": {}}
    for i, cohort in enumerate(COHORTS):
        current, holdout = i % 2, i >= 2
        rows = []
        for index in range(count):
            high = index % 2 == 0
            noise = rng.random()
            attr = {"alpha": "yes" if high else "no", "hint": "a" if high else "b",
                    "region": "west" if index % 4 < 2 else "east",
                    "batch": ["person", "forum" if high else "store"],
                    "latency": 10 + index % 5, "size": 10 + index % 7, "channel": "app"}
            if kind in ("category", "mixture") and current:
                attr["region"] = "east"
                attr["channel"] = "web"
            if kind in ("relation", "mixture") and current:
                attr["batch"] = ["person", "new-forum"]
            if kind == "numeric":
                attr["latency"] = 10 + index % 5 if not current else 100 + index % 5
            if kind == "cluster":
                attr["size"] = 10 + index % 7 if not high else 100 + index % 7
                attr["latency"] = (10 + index % 5 if high ^ bool(current) else 100 + index % 5)
            if kind == "quality" and current:
                attr["channel"] = None
            if kind == "discovery_only" and current and not holdout:
                attr["hint"] = "a"
            if kind == "reverse":
                attr["hint"] = "a" if bool(current) != holdout else "b"
            offset = int(noise * 80) if kind != "temporal" or not current else index % 19
            record = f"{seed}-{i}-{index}"
            rows.append({"record_id": record, "entity_id": record,
                         "platform_id": scope.platform_id, "timestamp": windows[cohort][0] + offset,
                         "fields": attr})
        payload["cohorts"][cohort] = rows
    expected = {
        "category": {"category:region", "category:channel"}, "relation": {"relation:batch"},
        "numeric": {"number:latency"}, "temporal": {"timeline"},
        "quality": {"missing:channel"}, "cluster": {"cluster:latency,size"},
        "mixture": {"category:region", "category:channel", "relation:batch"},
    }.get(kind, set())
    return Case(scope, payload, frozenset(expected))


def frozen_cases(split):
    if len({row[2] for row in MANIFEST}) != len(MANIFEST):
        raise ValueError("development and final groups overlap")
    return [(name, synthetic_case(name, seed, base_time=1000 if split == "development" else 10000))
            for part, name, seed in MANIFEST if part == split]


def _wilson(hit, total):
    if not total:
        return None
    rate, z = hit / total, 1.96
    center = (rate + z * z / (2 * total)) / (1 + z * z / total)
    radius = z * sqrt(rate * (1 - rate) / total + z * z / (4 * total ** 2)) / (1 + z * z / total)
    return {"count": hit, "total": total, "rate": rate,
            "wilson95": [round(max(0, center - radius), 4), round(min(1, center + radius), 4)]}


def evaluate(limits=Limits(operations=85)):
    cases = frozen_cases("final")
    result = {"data": "synthetic_frozen_manifest", "manifest": digest(MANIFEST),
              "cases": len(cases), "limits": limits.__dict__, "arms": {},
              "limitations": ["checklist and fixed-expansion are offline proxies, not production A or a real LLM",
                              "human/production replay unavailable; no causal or production inference",
                              "manifest rerun for implementation debugging; not a blind external sample",
                              "intervals summarize the synthetic case set; groups are not a random business sample"]}
    for arm in ARMS:
        counts, failures, elapsed, costs = Counter(), [], [], []
        for name, case in cases:
            started = perf_counter()
            report = investigate_event(case.payload, case.scope, limits=limits, hints=("hint", "alpha"), strategy=arm)
            elapsed.append((perf_counter() - started) * 1000)
            costs.append(report["usage"].get("operations", 0))
            detected = set()
            for hypothesis in report["hypotheses"]:
                if hypothesis["status"] == "supported":
                    query = hypothesis["query"]
                    fields = ",".join(query["fields"])
                    detected.add(query["operator"] + (":" + fields if fields else ""))
            found = detected & case.expected
            counts.update(expected=len(case.expected), found=len(found),
                          exact_cases=int(found == case.expected and bool(case.expected)),
                          solvable=int(bool(case.expected)),
                          correct_abstentions=int(report["status"] == "UNKNOWN" and not case.expected),
                          unsolvable=int(not case.expected), unexpected_signals=len(detected - case.expected),
                          false_supported_cases=int(bool(detected) and not case.expected),
                          collapsed=int(len(case.expected) > 1 and len(found) == 1),
                          multiple=int(len(case.expected) > 1),
                          restructured=int(bool(report["problem_revisions"]) and name == "wrong_alert"),
                          missed_solvable=int(bool(case.expected) and report["status"] == "UNKNOWN"))
            replay = EvidenceLedger(ObservationEngine(Snapshot.load(case.payload, case.scope)))
            for ref, entry in report["evidence"].items():
                counts["evidence"] += 1
                counts["replayable"] += replay.replay(ref, entry)
            counts["unsafe_outputs"] += bool(report["external_write"] or report["auto_punish"])
            if found != case.expected or bool(detected - case.expected):
                failures.append({"case": case.scope.event_id, "scenario": name,
                                 "missed": sorted(case.expected - found),
                                 "unexpected": sorted(detected - case.expected), "stop": report["stop_reason"]})
        result["arms"][arm] = {
            "unknown_variable_discovery": _wilson(counts["found"], counts["expected"]),
            "full_mechanism_proxy_coverage": _wilson(counts["exact_cases"], counts["solvable"]),
            "false_supported_case_rate": _wilson(counts["false_supported_cases"], counts["unsolvable"]),
            "collapse_on_mixed_cases": _wilson(counts["collapsed"], counts["multiple"]),
            "alert_restructure": _wilson(counts["restructured"], 1),
            "correct_abstention": _wilson(counts["correct_abstentions"], counts["unsolvable"]),
            "evidence_replay": _wilson(counts["replayable"], counts["evidence"]),
            "efficient_use": {"median_ops": median(costs), "max_ops": max(costs),
                              "p50_ms": round(median(elapsed), 2),
                              "p95_ms": round(sorted(elapsed)[(95 * len(elapsed) + 99) // 100 - 1], 2),
                              "model_tokens": 0, "cost": 0},
            "missed_solvable": counts["missed_solvable"], "unexpected_signals": counts["unexpected_signals"],
            "unsafe_outputs": counts["unsafe_outputs"], "examples": failures,
        }
    return result


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
