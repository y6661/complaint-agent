"""Validated, immutable inputs for the offline investigation."""
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from types import MappingProxyType

from .engine import CODE

COHORTS = ("before", "after", "holdout_before", "holdout_after")
FIELD_KINDS = {"category", "number", "relation"}
METRICS = {"record_count", "unique_entity_count", "record_rate", "entity_rate"}


def code(value):
    if not isinstance(value, str) or not CODE.fullmatch(value):
        raise ValueError("expected a short de-identified code")
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected integer in {low}..{high}")
    return value


def number(value):
    if type(value) not in (int, float) or not -1e15 <= value <= 1e15 or not isfinite(value):
        raise ValueError("expected a finite number within supported bounds")
    return value


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    return sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Scope:
    platform_id: str
    source_id: str
    fields: frozenset
    event_id: str

    def __post_init__(self):
        for value in (self.platform_id, self.source_id, self.event_id):
            code(value)
        if isinstance(self.fields, str):
            raise ValueError("expected an approved field collection")
        fields = frozenset(code(field) for field in self.fields)
        object.__setattr__(self, "fields", fields)


@dataclass(frozen=True)
class Field:
    name: str
    kind: str
    source: str
    meaning: str
    cutpoints: tuple


@dataclass(frozen=True)
class Row:
    entity: str
    timestamp: int
    values: tuple


@dataclass(frozen=True)
class Alert:
    event_id: str
    platform_id: str
    metric: str
    baseline: float | None
    current: float | None
    unit: str
    claim: str | None
    windows: tuple


@dataclass(frozen=True)
class Snapshot:
    alert: Alert
    source_id: str
    source_version: str
    fields: tuple
    cohorts: tuple
    exposure: tuple
    snapshot_hash: str
    unavailable_fields: tuple
    partitioned_population: bool = False

    @classmethod
    def load(cls, payload, scope):
        event = payload["event"]
        platform, event_id = code(event["platform_id"]), code(event["event_id"])
        source, version = code(payload["source_id"]), code(payload["source_version"])
        if (platform, source, event_id) != (scope.platform_id, scope.source_id, scope.event_id):
            raise PermissionError("source, platform or event outside scope")
        metric = event["metric"]
        if metric not in METRICS:
            raise ValueError("unsupported metric")
        claim = event.get("claim")
        if claim is not None and (not isinstance(claim, str) or len(claim) > 1000):
            raise ValueError("claim must be text of at most 1000 characters")
        values = tuple(number(event[key]) if event.get(key) is not None else None
                       for key in ("baseline", "current"))
        windows = tuple(_window(event["windows"][key]) for key in COHORTS)
        if windows[0][1] > windows[1][0] or windows[2][1] > windows[3][0]:
            raise ValueError("before and after windows must be ordered and disjoint")
        alert = Alert(event_id, platform, metric, *values, code(event["unit"]), claim, windows)
        partitioned = payload.get("partitioned_population", False)
        if type(partitioned) is not bool or (partitioned and windows[:2] != windows[2:]):
            raise ValueError("population partitions require matching time windows")

        definitions = payload["catalog"]
        if not isinstance(definitions, list) or len(definitions) > 12:
            raise ValueError("catalog must have at most 12 fields")
        fields, names = [], set()
        for item in definitions:
            name = code(item["name"])
            if name in names:
                raise ValueError("duplicate catalog field")
            names.add(name)
            if name not in scope.fields:
                continue
            kind = item["kind"]
            if kind not in FIELD_KINDS:
                raise ValueError("unsupported field kind")
            cuts = tuple(number(value) for value in item.get("cutpoints", ()))
            if (len(cuts) > 8 or tuple(sorted(set(cuts))) != cuts
                    or (cuts and kind != "number")):
                raise ValueError("numeric cutpoints must be unique and increasing")
            meaning = item.get("meaning", name)
            if not isinstance(meaning, str) or len(meaning) > 200:
                raise ValueError("invalid field meaning")
            fields.append(Field(name, kind, source, meaning, cuts))
        fields.sort(key=lambda field: field.name)

        seen_ids, entity_cohorts = set(), {}
        cohorts, exposure = [], []
        for index, name in enumerate(COHORTS):
            source_rows = payload["cohorts"][name]
            if not isinstance(source_rows, list) or len(source_rows) > 5000:
                raise ValueError("each cohort must have at most 5000 rows")
            start, end = windows[index]
            rows = []
            for row in source_rows:
                if row.get("platform_id") != platform:
                    raise PermissionError("cross-platform row rejected")
                record_id, entity = code(row["record_id"]), code(row["entity_id"])
                entity_group = index // 2 if partitioned else index
                if record_id in seen_ids or entity_cohorts.setdefault(entity, entity_group) != entity_group:
                    raise ValueError("duplicate record ID or entity overlap across cohorts")
                seen_ids.add(record_id)
                timestamp = integer(row["timestamp"], start, end - 1)
                raw = row["fields"]
                if not isinstance(raw, dict):
                    raise ValueError("fields must be an object")
                rows.append((record_id, Row(entity, timestamp, tuple(
                    _value(field, raw.get(field.name)) for field in fields))))
            cohorts.append(tuple(sorted(rows)))
            total = payload.get("exposure", {}).get(name)
            exposure.append(integer(total, 0, 10**12) if total is not None else None)

        withheld = tuple(sorted(names - scope.fields))
        fingerprint = digest({
            "event": (event_id, platform, metric, *values, alert.unit, claim, windows),
            "source": (source, version), "schema": [tuple(field.__dict__.values()) for field in fields],
            "withheld": withheld, "exposure": exposure, "partitioned_population": partitioned,
            "rows": [[(key, row.entity, row.timestamp, row.values) for key, row in group]
                     for group in cohorts],
        })
        return cls(alert, source, version, tuple(fields),
                   tuple(tuple(row for _, row in group) for group in cohorts),
                   tuple(exposure), fingerprint, withheld, partitioned)

    @property
    def field_positions(self):
        return MappingProxyType({field.name: i for i, field in enumerate(self.fields)})


def _window(value):
    start, end = value
    return integer(start, 0, 10**12 - 1), integer(end, start + 1, 10**12)


def _value(field, value):
    if value is None:
        return None
    if field.kind == "number":
        return number(value)
    if field.kind == "relation":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("expected a pair of relationship categories")
        return tuple(code(item) for item in value)
    return code(value)


def metric_facts(snapshot, metric):
    if metric not in METRICS:
        raise ValueError("unsupported metric")
    facts = []
    periods = ((0, 2), (1, 3)) if snapshot.partitioned_population else ((0,), (1,))
    for indices in periods:
        rows = [row for index in indices for row in snapshot.cohorts[index]]
        unique = len({row.entity for row in rows})
        denominators = [snapshot.exposure[index] for index in indices]
        denominator = sum(denominators) if all(value is not None for value in denominators) else None
        numerator = unique if metric.startswith(("unique", "entity")) else len(rows)
        rate = numerator / denominator if denominator else None
        facts.append({"records": len(rows), "unique_entities": unique,
                      "extra_records": len(rows) - unique, "exposure": denominator,
                      "numerator": numerator,
                      "value": rate if metric.endswith("_rate") else numerator})
    return facts
