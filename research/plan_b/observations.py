"""Read-only observation catalog and snapshot-bound, replayable evidence."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from math import exp
from statistics import mean

from .contracts import COHORTS, digest, metric_facts


@dataclass(frozen=True, order=True)
class Query:
    operator: str
    fields: tuple = ()


class ObservationEngine:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.fields = {field.name: field for field in snapshot.fields}
        self.positions = snapshot.field_positions
        queries = {Query("timeline"), Query("timeline_fine")}
        for field in snapshot.fields:
            queries.add(Query("missing", (field.name,)))
            queries.add(Query(field.kind, (field.name,)))
        for left, right in combinations(snapshot.fields, 2):
            op = "cluster" if left.kind == right.kind == "number" else "interaction"
            queries.add(Query(op, (left.name, right.name)))
        self.queries = frozenset(queries)

    def measure(self, query, split):
        if query not in self.queries or split not in ("discovery", "holdout"):
            raise PermissionError("query or split outside the observation catalog")
        indices = (0, 1) if split == "discovery" else (2, 3)
        positions = tuple(self.positions[name] for name in query.fields)
        cuts = self._cuts(query)
        centroids, scales = self._clusters(positions) if query.operator == "cluster" else ((), ())
        counts, entity_totals, members, entity_sets = [], [], [], []
        for index in indices:
            groups = defaultdict(set)
            entities = set()
            start, end = self.snapshot.alert.windows[index]
            for row in self.snapshot.cohorts[index]:
                entities.add(row.entity)
                values = tuple(row.values[position] for position in positions)
                label = self._label(query, values, cuts, centroids, scales,
                                    (row.timestamp - start) * (8 if query.operator == "timeline_fine" else 4)
                                    // (end - start))
                if label is not None:
                    groups[label].add(row.entity)
            if len(groups) > 32:
                return {"status": "high_cardinality", "samples": None}, ({}, {})
            counts.append(Counter({label: len(ids) for label, ids in groups.items()}))
            entity_totals.append(len(entities))
            entity_sets.append(entities)
            members.append(groups)
        labels = sorted(counts[0].keys() | counts[1].keys(), key=repr)
        result = {
            "status": "ok", "samples": entity_totals,
            "paired_entities": len(entity_sets[0] & entity_sets[1]),
            "windows": [self.snapshot.alert.windows[index] for index in indices],
            "cohorts": [COHORTS[index] for index in indices],
            "cutpoints": cuts, "centroids": centroids, "scales": scales,
            "groups": {label: (counts[0][label], counts[1][label]) for label in labels},
        }
        return result, tuple(members)

    def _cuts(self, query):
        cuts = []
        for name in query.fields:
            field = self.fields[name]
            if field.kind != "number":
                cuts.append(())
                continue
            if field.cutpoints:
                cuts.append(field.cutpoints)
                continue
            position = self.positions[name]
            data = sorted(row.values[position] for cohort in self.snapshot.cohorts[:2]
                          for row in cohort if row.values[position] is not None)
            cuts.append(tuple(sorted({data[len(data) * i // 4] for i in (1, 2, 3)}))
                        if data else ())
        return tuple(cuts)

    def _clusters(self, positions):
        points = [tuple(row.values[i] for i in positions) for group in self.snapshot.cohorts[:2]
                  for row in group if all(row.values[i] is not None for i in positions)]
        if not points:
            return (), ()
        scales = tuple((min(axis), max(max(axis) - min(axis), 1e-9)) for axis in zip(*points))
        points = [_normalize(point, scales) for point in points]
        centers = (min(points),)
        for _ in range(3):
            next_center = max(points, key=lambda point: (
                min(_distance(point, center) for center in centers), point))
            if next_center in centers:
                break
            centers += (next_center,)
        for _ in range(8):
            groups = [[] for _ in centers]
            for point in points:
                groups[_nearest(point, centers)].append(point)
            new = tuple(tuple(mean(axis) for axis in zip(*group)) if group else centers[i]
                        for i, group in enumerate(groups))
            if centers == new:
                break
            centers = new
        return tuple(sorted(centers)), scales

    def _label(self, query, values, cuts, centers, scales, bucket):
        if query.operator in ("timeline", "timeline_fine"):
            return f"period-{bucket}"
        if query.operator == "missing":
            return "missing" if values[0] is None else None
        if any(value is None for value in values):
            return None
        if query.operator == "cluster":
            return f"cluster-{_nearest(_normalize(values, scales), centers)}" if centers else None
        parts = []
        for name, value, boundaries in zip(query.fields, values, cuts):
            if self.fields[name].kind == "number":
                parts.append(f"bin-{bisect_right(boundaries, value)}")
            else:
                parts.extend(value if isinstance(value, tuple) else (value,))
        return tuple(parts)

    def evidence_result(self, query, split):
        result, members = self.measure(query, split)
        if result["status"] != "ok":
            return result, members
        groups = result.pop("groups")
        result["groups"] = [{"label": label, "counts": counts} for label, counts in groups.items()]
        return result, members


def _normalize(values, scales):
    return tuple((value - offset) / span for value, (offset, span) in zip(values, scales))


def _distance(left, right):
    return sum((a - b) ** 2 for a, b in zip(left, right))


def _nearest(point, centers):
    return min(range(len(centers)), key=lambda i: _distance(point, centers[i]))


def compare(result, label):
    if result["status"] != "ok":
        return 0, None, None
    n0, n1 = result["samples"]
    if min(n0, n1) == 0:
        return 0, None, None
    c0, c1 = next((row["counts"] for row in result["groups"] if row["label"] == label), (0, 0))
    effect = c1 / n1 - c0 / n0
    # Each shared entity contributes to both terms. Bound its total influence
    # instead of treating two observations of the same entity as independent.
    variance_bound = 1 / n0 + 1 / n1 + 2 * result["paired_entities"] / (n0 * n1)
    p_value = min(1.0, 2 * exp(-2 * effect ** 2 / variance_bound))
    return max(c0, c1), effect, p_value


class EvidenceLedger:
    def __init__(self, engine):
        self.engine = engine
        self.entries = {}

    def observe(self, query, split):
        result, members = self.engine.evidence_result(query, split)
        reference = self._add("observation", {"query": asdict(query), "split": split}, result)
        return reference, result, members

    def verify_metric(self, metric):
        result = metric_facts(self.engine.snapshot, metric)
        return self._add("metric", {"metric": metric}, result), result

    def _add(self, kind, parameters, value):
        snapshot = self.engine.snapshot
        entry = {"kind": kind, "source": snapshot.source_id, "version": snapshot.source_version,
                 "snapshot": snapshot.snapshot_hash, "platform": snapshot.alert.platform_id,
                 "event": snapshot.alert.event_id, "parameters": parameters, "result": value,
                 "quality": (value["status"] if kind == "observation" else
                             "complete" if all(item["value"] is not None for item in value)
                             else "missing_denominator"),
                 "independence": parameters.get("split", "discovery")}
        reference = digest(entry)
        self.entries[reference] = entry
        return reference

    def replay(self, reference, entry):
        parameters = entry["parameters"]
        if entry["kind"] == "metric":
            actual, _ = self.verify_metric(parameters["metric"])
        elif entry["kind"] == "observation":
            query = parameters["query"]
            actual, _, _ = self.observe(Query(query["operator"], tuple(query["fields"])),
                                        parameters["split"])
        else:
            return False
        return actual == reference == digest(entry)
