"""Permission-bound observation tools for the independent research runner."""
from dataclasses import dataclass, field
from types import MappingProxyType

from .contracts import METRICS, Scope, Snapshot, code, digest, integer, number
from .observations import EvidenceLedger, ObservationEngine, compare


@dataclass(frozen=True)
class Tool:
    name: str
    source: str
    version: str
    description: str
    parameters: tuple
    reader: object
    # Evidence strength is assigned by the integrator, never returned by the planner or reader.
    strength: int = 0
    cost: int = 1
    row_cost: int = 0
    probe: tuple | None = None
    family: str = "default"

    def __post_init__(self):
        for value in (self.name, self.source, self.version, self.family):
            code(value)
        if not callable(self.reader) or not isinstance(self.description, str) or len(self.description) > 200:
            raise ValueError("invalid observation tool")
        integer(self.strength, 0, 2)
        integer(self.cost, 1, 100)
        integer(self.row_cost, 0, 1_000_000)
        schema = {}
        for name, choices in self.parameters:
            name = code(name)
            if name in schema:
                raise ValueError("duplicate tool parameter")
            if choices == "label" and self.source == "snapshot":
                schema[name] = "label"
            else:
                schema[name] = tuple(dict.fromkeys(code(choice) for choice in choices))
                if not 1 <= len(schema[name]) <= 100:
                    raise ValueError("invalid catalog parameter choices")
        object.__setattr__(self, "parameters", tuple(schema.items()))
        if self.probe is not None:
            object.__setattr__(self, "probe", self.bind(dict(self.probe)))

    def bind(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) != {key for key, _ in self.parameters}:
            raise ValueError("arguments do not match the authorized tool schema")
        bound = []
        for key, choices in self.parameters:
            value = arguments[key]
            if choices == "label":
                if isinstance(value, (list, tuple)) and 1 <= len(value) <= 4:
                    value = tuple(code(part) for part in value)
                else:
                    value = code(value)
            elif value not in choices:
                raise PermissionError("parameter outside authorized choices")
            bound.append((key, value))
        return tuple(bound)


@dataclass(frozen=True)
class ToolGrant:
    scope: Scope
    allowed: frozenset = field(default_factory=frozenset)

    def __post_init__(self):
        object.__setattr__(self, "allowed", frozenset((code(source), code(tool))
                                                    for source, tool in self.allowed))


def _safe_values(values):
    if not isinstance(values, dict) or len(values) > 32:
        raise ValueError("tool output requires a bounded aggregate mapping")
    clean = {}
    for key, value in values.items():
        if isinstance(value, str):
            value = code(value)
        elif type(value) in (int, float):
            value = number(value)
        elif type(value) is not bool and value is not None:
            raise ValueError("tool output must contain scalar observations")
        clean[code(key)] = value
    return clean


MAX_EXCERPT = 2000  # 单条证据的原文摘录上限（字符）；摘录是不可信数据，只给模型阅读和核对引文


class Catalog:
    def __init__(self, snapshot, grant, tools, limits):
        self.scope = grant.scope
        self.snapshot = snapshot
        self.limits = limits
        self.engine = ObservationEngine(snapshot)
        self.ledger = EvidenceLedger(self.engine)
        self.tools = {}
        self.calls = {}
        self.queries = {f"q{index}": query for index, query in enumerate(sorted(self.engine.queries))}
        for spec in tools:
            if spec.source == "snapshot":
                raise PermissionError("snapshot namespace is reserved")
            if (spec.source, spec.name) in grant.allowed:
                self._register(spec)
        if any(snapshot.cohorts):
            options = tuple(sorted(METRICS))
            self._register(Tool("metric", "snapshot", snapshot.source_version, "Recompute a population metric",
                                (("metric", options),), self._metric, strength=2,
                                row_cost=sum(map(len, snapshot.cohorts)), family="aggregate"))
            size = sum(map(len, snapshot.cohorts))
            probe = next((key for key, query in self.queries.items() if query.operator == "timeline"), None)
            choices = tuple(self.queries)
            self._register(Tool("open_distribution", "snapshot", snapshot.source_version,
                                "Open discovery of authorized cohort aggregates", (("query", choices),),
                                self._discovery, row_cost=size * 12, probe=(("query", probe),), family="aggregate"))
            self._register(Tool("validate_distribution", "snapshot", snapshot.source_version,
                                "Two-cohort verification of an observed group effect",
                                (("query", choices), ("label", "label")), self._validate,
                                strength=2, cost=2, row_cost=size * 24, family="aggregate"))

    def _register(self, spec):
        if spec.name in self.tools:
            raise ValueError("duplicate observation tool")
        self.tools[spec.name] = spec

    def describe(self):
        return [{"name": spec.name, "description": spec.description, "parameters": dict(spec.parameters),
                 "strength": spec.strength, "cost": spec.cost} for spec in self.tools.values()]

    def bind(self, name, arguments):
        if not isinstance(name, str) or name not in self.tools:
            raise PermissionError("tool outside authorized catalog")
        return self.tools[name].bind(arguments)

    def execute(self, name, params):
        key = name, params
        if key in self.calls:
            return self.calls[key], False
        spec = self.tools[name]
        try:
            result = spec.reader(self.scope, MappingProxyType(dict(params)))
            if not isinstance(result, dict) or set(result) - {"signals", "phenomena", "references", "excerpt"}:
                raise ValueError("invalid tool response")
            excerpt = result.get("excerpt")
            if excerpt is not None and (spec.source == "snapshot" or not isinstance(excerpt, str)
                                        or len(excerpt) > MAX_EXCERPT):
                raise ValueError("invalid excerpt")
            signals = _safe_values(result.get("signals", {}))
            phenomena = _safe_values(result.get("phenomena", {}))
            refs = tuple(result.get("references", ())) if spec.source == "snapshot" else ()
            if any(ref not in self.ledger.entries for ref in refs):
                raise ValueError("invalid reference from snapshot tool")
        except Exception as exc:
            status = "permission_denied" if isinstance(exc, PermissionError) else "tool_unavailable"
            signals, phenomena, refs, excerpt = {}, {}, (), None
        else:
            status = "observed" if any(v is not None for v in (*signals.values(), *phenomena.values())) else "unavailable"
        entry = {"kind": "cognitive_observation", "tool": name, "source": spec.source,
                 "version": spec.version, "scope": self.scope.platform_id,
                 "event": self.scope.event_id, "snapshot": self.snapshot.snapshot_hash,
                 "arguments": dict(params), "family": f"{spec.source}.{spec.family}",
                 "strength": spec.strength, "status": status, "signals": signals,
                 "phenomena": phenomena, "references": refs}
        if excerpt:  # 只有案件工具会带原文摘录；聚合工具的证据条目保持原样
            entry["excerpt"] = excerpt
        reference = digest(entry)
        self.ledger.entries[reference] = entry
        self.calls[key] = reference
        return reference, True

    def _metric(self, _scope, args):
        ref, pair = self.ledger.verify_metric(args["metric"])
        baseline, current = (item["value"] for item in pair)
        return {"signals": {"baseline": baseline, "current": current,
                            "changed": None if baseline is None or current is None else baseline != current},
                "references": (ref,)}

    def _discovery(self, _scope, args):
        query = self.queries[args["query"]]
        ref, result, _ = self.ledger.observe(query, "discovery")
        if result["status"] != "ok":
            return {"references": (ref,)}
        labels = [item["label"] for item in result["groups"]]
        changes = [(label, compare(result, label)[1]) for label in labels]
        observed = {f"{args['query']}.{index}": effect for index, (_, effect) in enumerate(changes)
                    if effect is not None and abs(effect) >= self.limits.min_effect}
        return {"phenomena": observed, "references": (ref,)}

    def _validate(self, _scope, args):
        query = self.queries[args["query"]]
        d_ref, discovery, _ = self.ledger.observe(query, "discovery")
        h_ref, holdout, _ = self.ledger.observe(query, "holdout")
        d_support, d_effect, _ = compare(discovery, args["label"])
        h_support, h_effect, p_bound = compare(holdout, args["label"])
        qualified = (d_effect is not None and h_effect is not None
                     and min(*discovery["samples"], *holdout["samples"]) >= self.limits.min_entities
                     and min(d_support, h_support) >= self.limits.min_support
                     and abs(h_effect) >= self.limits.min_effect
                     and p_bound <= self.limits.alpha / (len(self.queries) * 32))
        direction = None
        if qualified:
            if h_effect > 0 and d_effect >= self.limits.min_effect:
                direction = "increase"
            elif h_effect < 0 and d_effect <= -self.limits.min_effect:
                direction = "decrease"
        return {"signals": {"replicated_direction": direction,
                            "independent_holdout_direction": ("increase" if h_effect > 0 else "decrease")
                            if qualified else None},
                "references": (d_ref, h_ref)}


def replay_observation(payload, grant, tools, limits, reference, entry):
    """Repeat a registered observation against unchanged, approved offline sources."""
    try:
        catalog = Catalog(Snapshot.load(payload, grant.scope), grant, tools, limits)
        name = entry["tool"]
        params = catalog.bind(name, entry["arguments"])
        actual, _ = catalog.execute(name, params)
        return actual == reference == digest(entry)
    except (KeyError, ValueError, TypeError, PermissionError):
        return False
