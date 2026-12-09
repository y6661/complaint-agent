"""Plan B: isolated, read-only categorical observation research prototype."""
from collections import Counter
from itertools import combinations, islice
import re

MISSING = "__missing__"
CODE = re.compile(r"[A-Za-z0-9_.-]{1,48}\Z")


def investigate(snapshot, *, max_ops=40, min_rows=20, min_group=5,
                min_effect=0.20, hints=()):
    """Compare two discovery and two holdout cohorts; never infer causality.

    Budget units: one field-set scan or one candidate validation. Input must be
    an offline, already authorized, de-identified single-platform snapshot.
    """
    if type(max_ops) is not int or not 4 <= max_ops <= 200:
        raise ValueError("max_ops must be 4..200")
    if type(min_rows) is not int or not 2 <= min_rows <= 5000:
        raise ValueError("invalid min_rows")
    if type(min_group) is not int or not 1 <= min_group <= 5000:
        raise ValueError("invalid min_group")
    if type(min_effect) not in (int, float) or not 0 < min_effect <= 1:
        raise ValueError("invalid min_effect")
    platform = snapshot["platform_id"]
    fields = snapshot["allowed_fields"]
    if not isinstance(platform, str) or not CODE.fullmatch(platform):
        raise ValueError("invalid platform")
    if (not isinstance(fields, list) or not 1 <= len(fields) <= 12
            or any(not isinstance(f, str) or not CODE.fullmatch(f) for f in fields)
            or len(set(fields)) != len(fields)):
        raise ValueError("invalid authorized field list")
    fields = sorted(fields)
    seen_ids, cohorts = set(), []
    for name in ("before", "after", "holdout_before", "holdout_after"):
        rows = snapshot[name]
        if not isinstance(rows, list) or len(rows) > 5000:
            raise ValueError("cohort must contain at most 5000 rows")
        clean = []
        for row in rows:
            if row.get("platform_id") != platform:
                raise ValueError("cross-platform row rejected")
            rid = row.get("id")
            if not isinstance(rid, str) or not rid or rid in seen_ids:
                raise ValueError("missing or overlapping sample ID")
            seen_ids.add(rid)
            values = row["fields"]
            if not isinstance(values, dict):
                raise ValueError("fields must be an object")
            item = {}
            for f in fields:
                v = values.get(f)
                if v is not None and (not isinstance(v, str) or v == MISSING
                                      or not CODE.fullmatch(v)):
                    raise ValueError("approved fields must contain safe category codes")
                item[f] = MISSING if v is None else v
            clean.append(item)
        cohorts.append(clean)
    before, after, hb, ha = cohorts
    budget, hypotheses, trace, seen, covered = max_ops, [], [], set(), set()
    scans, skipped = [], []

    def spend(kind, detail):
        nonlocal budget
        if budget <= 0:
            return False
        budget -= 1
        trace.append({"op": kind, "detail": detail, "remaining": budget})
        return True

    def key(row, fs):
        return tuple(row[f] for f in fs)

    def counts(rows, fs):
        return Counter(key(row, fs) for row in rows)

    def delta(a, b, fs, vs):
        n0, n1 = counts(a, fs)[vs], counts(b, fs)[vs]
        effect = n1 / len(b) - n0 / len(a) if a and b else None
        return {"before_count": n0, "after_count": n1,
                "before_n": len(a), "after_n": len(b), "effect": effect}

    def enough(d):
        return (min(d["before_n"], d["after_n"]) >= min_rows
                and max(d["before_count"], d["after_count"]) >= min_group)

    def evaluate(fs, vs, origin):
        ident = (fs, vs)
        if ident in seen or not spend("validate", list(fs)):
            return
        seen.add(ident)
        d, h = delta(before, after, fs, vs), delta(hb, ha, fs, vs)
        if not enough(d) or not enough(h):
            state = "insufficient"
        elif (abs(d["effect"]) >= min_effect and abs(h["effect"]) >= min_effect
              and d["effect"] * h["effect"] > 0):
            state = "replicated_association"
        else:
            state = "not_replicated"
        if state == "replicated_association" and d["effect"] > 0:
            covered.update(i for i, row in enumerate(after) if key(row, fs) == vs)
        hypotheses.append({"id": f"H{len(hypotheses)+1}", "fields": list(fs),
                           "values": list(vs), "origin": origin, "state": state,
                           "prediction": "same-direction cohort share change on holdout",
                           "discovery": d, "holdout": h})

    def scan(fs):
        if not spend("observe", list(fs)):
            return None
        scans.append(list(fs))
        a, b = counts(before, fs), counts(after, fs)
        if len(a.keys() | b.keys()) > 32:
            skipped.append({"fields": list(fs), "reason": "high_cardinality"})
            return None
        if min(len(before), len(after)) < min_rows:
            return None
        candidates = []
        for vs in a.keys() | b.keys():
            if (fs, vs) in seen or max(a[vs], b[vs]) < min_group:
                continue
            effect = b[vs] / len(after) - a[vs] / len(before)
            if abs(effect) >= min_effect:
                residual = sum(key(r, fs) == vs and i not in covered
                               for i, r in enumerate(after)) if effect > 0 else 0
                candidates.append((vs, effect, residual))
        if not candidates:
            return None
        # One candidate per field-set per pass; no fixed risk categories.
        vs, effect, residual = min(candidates, key=lambda x: (-abs(x[1]), -x[2], x[0]))
        return fs, vs, effect, residual

    def explore(groups, reserve, origin):
        # Budget includes both scans and validation; reserve for a new search space.
        count = max(0, (budget - reserve) // 2)
        found = [c for fs in groups[:count] if (c := scan(fs)) is not None]
        for fs, vs, _, _ in sorted(found, key=lambda x: (-x[3], -abs(x[2]), x[0], x[1])):
            evaluate(fs, vs, origin)

    # Optional caller hypotheses are not privileged: at most one quarter of budget.
    for hint in islice(hints, min(8, max_ops // 4)):
        fs, vs = tuple(hint["fields"]), tuple(hint["values"])
        if (not 1 <= len(fs) <= 2 or len(fs) != len(vs)
                or len(set(fs)) != len(fs) or any(f not in fields for f in fs)
                or any(not isinstance(v, str) or not CODE.fullmatch(v) for v in vs)):
            raise ValueError("hint outside authorized observation schema")
        ordered = sorted(zip(fs, vs))
        evaluate(tuple(f for f, _ in ordered), tuple(v for _, v in ordered), "input_hint")
    singles = [(f,) for f in fields]
    pairs = list(combinations(fields, 2))
    reserve = min(budget, max(2, max_ops // 3)) if pairs else 0
    explore(singles, reserve, "open_observation")
    supported = [h for h in hypotheses if h["state"] == "replicated_association"]
    if not supported:
        trace.append({"op": "reframe", "detail": "no replicated explanation; reopen observation space",
                      "remaining": budget})
        origin = "reframed_interaction"
    else:
        trace.append({"op": "reframe", "detail": "inspect uncovered observations; association is not attribution",
                      "remaining": budget})
        origin = "residual_interaction"
    # Never condition the comparison on a post-hoc subset; residuals rank queries only.
    explore(pairs, 0, origin)
    # Spend remaining budget on unscanned fields instead of repeating failed hypotheses.
    remaining_groups = [fs for fs in singles + pairs if list(fs) not in scans]
    explore(remaining_groups, 0, "extended_observation")
    supported = [h for h in hypotheses if h["state"] == "replicated_association"]
    reason = ("associations_only" if supported else
              "insufficient_evidence" if not hypotheses or any(h["state"] == "insufficient" for h in hypotheses)
              else "no_replication")
    return {"platform_id": platform, "status": "ASSOCIATIONS_FOUND" if supported else "UNKNOWN",
            "reason": reason, "root_cause_status": "UNKNOWN",
            "hypotheses": hypotheses, "trace": trace,
            "budget_used": max_ops - budget, "budget_remaining": budget,
            "cohort_sizes": [len(c) for c in cohorts], "scanned": scans,
            "unscanned": [list(fs) for fs in singles + pairs if list(fs) not in scans],
            "skipped": skipped, "stop_reason": "budget_limited" if any(list(fs) not in scans for fs in singles + pairs) else "configured_space_exhausted",
            "uncovered_after_rows": len(after) - len(covered),
            "coverage_is_not_causal_attribution": True, "human_review_required": True,
            "external_write": False, "auto_punish": False}
