"""Prepare and score a frozen, matched four-arm investigation comparison."""
import argparse
import hashlib
import json
import math
import random
import secrets
from pathlib import Path

ARMS = ("human", "plan_a", "prompt_plus", "plan_b")
UNKNOWN = "UNKNOWN"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")


def index(rows, key):
    output = {}
    for row in rows:
        identifier = row[key]
        if not isinstance(identifier, str) or not identifier or identifier in output:
            raise ValueError(f"duplicate or invalid {key}")
        output[identifier] = row
    return output


def codes(values):
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise ValueError("expected a list of non-empty identifiers")
    if len(set(values)) != len(values):
        raise ValueError("duplicate finding identifier")
    return set(values)


def measurement(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("measurements must be finite and non-negative")
    return value


def prepare(cases_path, outputs_path, private_path, packet_path):
    if private_path.resolve() == packet_path.resolve() or private_path.exists() or packet_path.exists():
        raise ValueError("choose two distinct, unused output paths")
    payload = read(cases_path)
    data_kind = payload["data_kind"]
    if data_kind not in ("synthetic", "deidentified_real"):
        raise ValueError("record the origin of the evaluation cases")
    cases = index(payload["cases"], "case_id")
    outcomes = {}
    for row in read(outputs_path):
        key = row["case_id"], row["arm"]
        if key in outcomes:
            raise ValueError("each case and arm must appear once")
        outcomes[key] = row
    if not cases or set(outcomes) != {(case, arm) for case in cases for arm in ARMS}:
        raise ValueError("every arm must run the same complete case set")
    packet, answer_key, truth = [], {}, {}
    for case_id, case in cases.items():
        context = case["case_text"]
        if not isinstance(context, str) or not context.strip():
            raise ValueError("empty case text")
        expected = case.get("root_cause")
        if not isinstance(expected, str) or not expected:
            raise ValueError("use UNKNOWN to mark an unanswerable case")
        truth[case_id] = {"findings": sorted(codes(case["findings"])), "root_cause": expected}
        for arm in ARMS:
            row = outcomes[case_id, arm]
            findings = row["findings"]
            codes([item["id"] for item in findings])
            proposed = row["root_cause"]
            if not isinstance(proposed, str) or not proposed:
                raise ValueError("every report must use a cause identifier or UNKNOWN")
            blind_id = secrets.token_hex(8)
            # Fixed fields keep arm, timing, cost and truth out of the judge packet.
            visible = {"blind_id": blind_id, "case_text": context, "root_cause": proposed,
                       "findings": [{"id": item["id"], "evidence": item["evidence"]} for item in findings]}
            packet.append(visible)
            answer_key[blind_id] = {
                "arm": arm, "case_id": case_id, "root_cause": proposed, "findings": [item["id"] for item in findings],
                "human_seconds": measurement(row.get("human_seconds")), "cost_cny": measurement(row.get("cost_cny")),
            }
    random.SystemRandom().shuffle(packet)
    write(packet_path, packet)
    manifest = {"data_kind": data_kind, "input_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest(),
                "packet_sha256": hashlib.sha256(packet_path.read_bytes()).hexdigest(),
                "answer_key": answer_key, "truth": truth}
    write(private_path, manifest)


def ratio(n, d):
    return {"numerator": n, "denominator": d, "value": n / d if d else None}


def mean(values):
    present = [value for value in values if value is not None]
    return {"n": len(present), "total_n": len(values), "mean": sum(present) / len(present) if present else None}


def score(private_path, packet_path, judges_path):
    frozen = read(private_path)
    if frozen["packet_sha256"] != hashlib.sha256(packet_path.read_bytes()).hexdigest():
        raise ValueError("judge packet differs from its frozen copy")
    key, truth = frozen["answer_key"], frozen["truth"]
    judgments = index(read(judges_path), "blind_id")
    if set(judgments) != set(key):
        raise ValueError("each frozen report requires exactly one adjudicated judgment")
    counts = {arm: dict(findings=0, expected=0, incorrect=0, definite=0, abstained=0,
                        unanswerable=0, false_abstained=0, answerable=0, seconds=[], cost=[]) for arm in ARMS}
    for blind_id, row in key.items():
        judge = judgments[blind_id]
        approved = codes(judge["accepted_findings"])
        if not approved <= set(row["findings"]) or type(judge["cause_supported"]) is not bool:
            raise ValueError("judgment must reference submitted findings and mark support true/false")
        expected = truth[row["case_id"]]
        arm = counts[row["arm"]]
        arm["findings"] += len(approved.intersection(expected["findings"]))
        arm["expected"] += len(expected["findings"])
        definite = row["root_cause"] != UNKNOWN
        answerable = expected["root_cause"] != UNKNOWN
        arm["definite"] += definite
        arm["incorrect"] += definite and (row["root_cause"] != expected["root_cause"] or not judge["cause_supported"])
        arm["unanswerable"] += not answerable
        arm["abstained"] += not definite and not answerable
        arm["answerable"] += answerable
        arm["false_abstained"] += not definite and answerable
        arm["seconds"].append(row["human_seconds"])
        arm["cost"].append(row["cost_cny"])
    return {"data_kind": frozen["data_kind"], "cases": len(truth), "arms": {
        arm: {"valid_finding_rate": ratio(n["findings"], n["expected"]),
              "wrong_attribution_rate": ratio(n["incorrect"], n["definite"]),
              "correct_abstention_rate": ratio(n["abstained"], n["unanswerable"]),
              "unnecessary_abstention_rate": ratio(n["false_abstained"], n["answerable"]),
              "human_seconds": mean(n["seconds"]), "cost_cny": mean(n["cost"])}
        for arm, n in counts.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    prep = commands.add_parser("prepare")
    for name in ("cases", "outputs", "private", "packet"):
        prep.add_argument(name, type=Path)
    evaluate = commands.add_parser("score")
    for name in ("private", "packet", "judgments", "report"):
        evaluate.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.cases, args.outputs, args.private, args.packet)
    else:
        write(args.report, score(args.private, args.packet, args.judgments))


if __name__ == "__main__":
    main()
