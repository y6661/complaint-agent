"""Budgeted offline investigation. Model proposals are finite replay data."""
from collections import Counter
from dataclasses import asdict, dataclass, field
from itertools import islice
from math import isclose
from time import monotonic

from .contracts import Snapshot, code, digest, integer, number
from .observations import EvidenceLedger, ObservationEngine, Query, compare


@dataclass(frozen=True)
class Limits:
    operations: int = 40
    seconds: float = 5
    row_visits: int = 600_000
    replay_rounds: int = 5
    reframes: int = 3
    min_entities: int = 20
    min_support: int = 5
    min_effect: float = .20
    alpha: float = .05

    def __post_init__(self):
        integer(self.operations, 4, 200)
        integer(self.row_visits, 1, 10_000_000)
        integer(self.replay_rounds, 0, 20)
        integer(self.reframes, 0, 10)
        integer(self.min_entities, 2, 5000)
        integer(self.min_support, 1, 5000)
        # 聚合调查用几秒；案件调查要等真实模型多轮回复，上限放到 600 秒
        if not (0 < number(self.seconds) <= 600 and 0 < number(self.min_effect) <= 1
                and 0 < number(self.alpha) <= .10):
            raise ValueError("invalid time, effect or significance limit")


class Budget:
    def __init__(self, limits):
        self.limits = limits
        self.deadline = monotonic() + limits.seconds
        self.spent = Counter()
        self.trace = []

    def spend(self, action, rows=0, **detail):
        if self.stop(rows):
            return False
        limit = {"proposal": self.limits.replay_rounds, "reframe": self.limits.reframes}
        if action in limit and self.spent[action] >= limit[action]:
            return False
        self.spent[action] += 1
        self.spent["operations"] += 1
        self.spent["row_visits_charged"] += rows
        self.trace.append({"action": action, **detail})
        return True

    def stop(self, rows=0):
        if monotonic() >= self.deadline:
            return "time_budget"
        if self.spent["operations"] >= self.limits.operations:
            return "operation_budget"
        if self.spent["row_visits_charged"] + rows > self.limits.row_visits:
            return "row_budget"
        return None


@dataclass
class Hypothesis:
    hypothesis_id: str
    query: Query
    label: tuple | str
    prediction: str
    discovery_effect: float
    discovery_ref: str
    problem_revision: int
    status: str = "planned"
    holdout_effect: float | None = None
    holdout_ref: str | None = None
    validation_bound: float | None = None


@dataclass
class ProblemState:
    alert_metric: str
    revisions: list = field(default_factory=list)
    current: int = 0

    def revise(self, metric, reason, evidence):
        self.revisions.append({"id": len(self.revisions) + 1, "parent_revision": self.current,
                               "metric": metric, "reason": reason, "evidence": tuple(evidence)})
        self.current = self.revisions[-1]["id"]


def investigate_event(payload, scope, *, limits=Limits(), hints=(), replay=(), strategy="full"):
    """Run on authorized, de-identified records. Returns evidence and a human review draft."""
    if strategy not in {"checklist", "fixed_expansion", "dynamic", "full"}:
        raise ValueError("unknown investigation strategy")
    return Investigation(Snapshot.load(payload, scope), limits, hints, replay, strategy).run()


class Investigation:
    def __init__(self, snapshot, limits, hints, replay, strategy):
        self.snapshot = snapshot
        self.limits = limits
        self.strategy = strategy
        self.engine = ObservationEngine(snapshot)
        self.ledger = EvidenceLedger(self.engine)
        self.budget = Budget(limits)
        self.problem = ProblemState(snapshot.alert.metric)
        self.hints = set()
        for name in islice(hints, 12):
            candidate = code(name)
            if candidate not in self.engine.fields:
                raise PermissionError("hint outside authorized catalog")
            self.hints.add(candidate)
        self.proposals = islice(replay, 20)
        self.hypotheses = []
        self.scanned = set()
        self.rejected = []
        self.failures = set()
        self.missing = set()
        self.holdout = {}
        self.covered = set()
        self.members = {}
        self.signal_signatures = {}
        self.after_entities = {row.entity for row in snapshot.cohorts[1]}
        self.alert_verification = "unverified"
        self.original_metric_evidence = None
        self.supplemental_queries = set()
        self.reopened = False
        self.finer_time = False
        self.last_investigation_action = None
        self.discovery_rows = sum(map(len, snapshot.cohorts[:2]))
        self.validation_rows = sum(map(len, snapshot.cohorts[2:]))
        self.metric_rows = self.discovery_rows
        if snapshot.partitioned_population:
            self.metric_rows += self.validation_rows

    def run(self):
        self._verify_alert()
        if self.strategy == "full":
            self._review_problem()
        available = self._available()
        stop = None
        while available - self.scanned or any(h.status == "planned" for h in self.hypotheses):
            stop = self.budget.stop()
            if stop:
                break
            rows_left = self.limits.row_visits - self.budget.spent["row_visits_charged"]
            pending = [h for h in self.hypotheses if h.status == "planned"
                       and self._validation_cost(h.query) <= rows_left]
            unscanned = {q for q in available - self.scanned if self._cost(q) <= rows_left}
            query = min(unscanned, key=self._query_priority) if unscanned else None
            if not pending and query is None:
                stop = "row_budget"
                break
            # Spend at least one third of the operation cap on independent discovery when possible.
            open_quota = min(len(available), max(1, self.limits.operations // 3))
            if pending and (not query or len(self.scanned) >= open_quota
                            or (self.strategy == "dynamic" and self.holdout)):
                next_hypothesis = min(pending, key=self._hypothesis_priority)
                if (not unscanned or self._query_priority(query)[0] >= 2
                        or self.last_investigation_action == "observe"):
                    if not self._validate(next_hypothesis):
                        stop = self.budget.stop(self._validation_cost(next_hypothesis.query))
                        break
                    if self.strategy == "full":
                        self._reframe_search()
                        self._replay_proposal()
                        available = self._available()
                    continue
            if query is None:
                break
            if not self._observe(query):
                stop = self.budget.stop(self._cost(query))
                break
            if self.strategy == "full":
                self._reframe_search()
                self._replay_proposal()
                available = self._available()
        if not stop and monotonic() >= self.budget.deadline:
            stop = "time_budget"
        return self._result(stop)

    def _verify_alert(self):
        if not self.budget.spend("verify_metric", self.metric_rows):
            return
        alert = self.snapshot.alert
        reference, facts = self.ledger.verify_metric(alert.metric)
        self.original_metric_evidence = reference
        pairs = list(zip((alert.baseline, alert.current), (item["value"] for item in facts)))
        if any(value is None or claimed is None for claimed, value in pairs):
            self.alert_verification = "insufficient"
            self.failures.add("insufficient_metric_evidence")
            if any(item["value"] is None for item in facts):
                self.missing.add("positive_exposure_denominators")
        elif all(isclose(claimed, value, rel_tol=1e-6, abs_tol=1e-9) for claimed, value in pairs):
            self.alert_verification = "verified"
        else:
            self.alert_verification = "mismatch"
            self.failures.add("alert_measurement_mismatch")

    def _review_problem(self):
        original = self.original_metric_evidence
        if not original:
            return
        before, after = self.ledger.entries[original]["result"]
        reason, metric = None, self.problem.alert_metric
        if metric in ("record_count", "record_rate") and before["extra_records"] != after["extra_records"]:
            reason = "record_and_entity_counts_diverge"
            metric = "entity_rate" if metric.endswith("_rate") else "unique_entity_count"
        elif (metric in ("record_count", "unique_entity_count")
              and before["exposure"] and after["exposure"]
              and before["exposure"] != after["exposure"]):
            reason = "exposure_denominator_changed"
            metric = "record_rate" if metric == "record_count" else "entity_rate"
        elif self.alert_verification == "mismatch":
            reason = "replace_claimed_values_with_recomputed_metric"
        if reason and self.budget.spend("reframe", self.metric_rows, reason=reason):
            reference, _ = self.ledger.verify_metric(metric)
            self.problem.revise(metric, reason, (original, reference))
            if any(item["value"] is None for item in self.ledger.entries[reference]["result"]):
                self.missing.add("positive_exposure_denominators")
        if not before["exposure"] or not after["exposure"]:
            self.missing.add("positive_exposure_denominators")

    def _available(self):
        catalog = self.engine.queries
        if self.strategy == "full":
            return {q for q in catalog
                    if q in self.supplemental_queries or (
                        q.operator != "timeline_fine" and (self.reopened or len(q.fields) <= 1))
                    or (q.operator == "timeline_fine" and self.finer_time)}
        if self.strategy == "dynamic":
            return {q for q in catalog if q.fields and set(q.fields) <= self.hints}
        fixed = sorted(self.hints)
        if self.strategy == "fixed_expansion":
            fixed += sorted(self.engine.fields.keys() - self.hints)[:2]
        return {q for q in catalog if len(q.fields) == 1 and q.fields[0] in fixed
                and (self.strategy == "fixed_expansion" or q.operator != "missing")}

    def _query_priority(self, query):
        if query is None:
            return (3, 0, "")
        if query in self.supplemental_queries or query.operator == "timeline_fine":
            return (0, 0, query)
        if self.reopened and len(query.fields) == 2:
            return (1, self._failed_field_count(query), query)
        return (2, (query.operator == "missing") * 2 - (len(query.fields) == 1
                 and query.fields[0] in self.hints), query)

    def _failed_field_count(self, query):
        failed = {name for h in self.hypotheses if h.status in ("contradicted", "not_replicated")
                  for name in h.query.fields}
        return len(failed.intersection(query.fields))

    def _cost(self, query, holdout=False):
        preparation = self.discovery_rows * (10 if query.operator == "cluster" else
                     sum(self.engine.fields[name].kind == "number" for name in query.fields))
        return preparation + (self.validation_rows if holdout else self.discovery_rows)

    def _observe(self, query):
        if not self.budget.spend("observe", self._cost(query), query=asdict(query)):
            return False
        self.scanned.add(query)
        self.last_investigation_action = "observe"
        reference, result, members = self.ledger.observe(query, "discovery")
        if result["status"] != "ok":
            self.failures.add(result["status"])
            return True
        if min(result["samples"]) < self.limits.min_entities:
            self.failures.add("insufficient_sample")
            return True
        for group in result["groups"]:
            label = group["label"]
            support, effect, _ = compare(result, label)
            if support < self.limits.min_support or abs(effect) < self.limits.min_effect:
                continue
            ident = f"H{len(self.hypotheses) + 1}"
            prediction = "increase" if effect > 0 else "decrease"
            self.hypotheses.append(Hypothesis(ident, query, label, prediction, effect,
                                             reference, self.problem.current))
            self.members[ident] = members[1].get(label, ()) if effect > 0 else ()
            self.signal_signatures[ident] = self._membership_signature(members, label)
        return True

    def _validation_cost(self, query):
        return 0 if query in self.holdout else self._cost(query, holdout=True)

    def _hypothesis_priority(self, item):
        uncovered = len(set(self.members[item.hypothesis_id]) - self.covered)
        cost = 1 + self._validation_cost(item.query)
        return (-(abs(item.discovery_effect) * (1 + uncovered / max(1, len(self.after_entities)))) / cost,
                item.query, repr(item.label))

    def _validate(self, hypothesis):
        query = hypothesis.query
        if not self.budget.spend("validate", self._validation_cost(query), hypothesis=hypothesis.hypothesis_id):
            return False
        self.last_investigation_action = "validate"
        if query not in self.holdout:
            reference, result, groups = self.ledger.observe(query, "holdout")
            signatures = {row["label"]: self._membership_signature(groups, row["label"])
                          for row in result.get("groups", ())}
            self.holdout[query] = reference, result, signatures
        reference, result, signatures = self.holdout[query]
        hypothesis.holdout_ref = reference
        support, effect, bound = compare(result, hypothesis.label)
        hypothesis.holdout_effect, hypothesis.validation_bound = effect, bound
        family_limit = len(self.engine.queries) * 32
        if (effect is None or min(result["samples"]) < self.limits.min_entities
                or support < self.limits.min_support):
            hypothesis.status = "insufficient"
            self.failures.add(result["status"] if result["status"] != "ok" else "insufficient_sample")
        elif abs(effect) < self.limits.min_effect or bound > self.limits.alpha / family_limit:
            hypothesis.status = "not_replicated"
            self.failures.add("not_replicated")
        elif effect * hypothesis.discovery_effect < 0:
            hypothesis.status = "contradicted"
            self.failures.add("prediction_contradicted")
        else:
            hypothesis.status = "supported"
            self.signal_signatures[hypothesis.hypothesis_id] += signatures[hypothesis.label]
            self.covered.update(self.members[hypothesis.hypothesis_id])
        return True

    def _reframe_search(self):
        coarse_time = Query("timeline")
        if (self.reopened and not self.finer_time and self.after_entities - self.covered
                and coarse_time in self.scanned
                and (any(h.status == "supported" for h in self.hypotheses)
                     or len(self.scanned) >= 3 * len(self.engine.queries) // 4)
                and self.budget.spend("reframe", reason="broaden_time_resolution")):
            self.finer_time = True
        if self.reopened or not any(len(q.fields) == 2 for q in self.engine.queries - self.scanned):
            return
        supported = any(item.status == "supported" for item in self.hypotheses)
        validated = any(item.status != "planned" for item in self.hypotheses)
        exhausted_singles = not (self._available() - self.scanned)
        if supported and self.after_entities - self.covered:
            reason = "uncovered_observations"
            self.failures.add("incomplete_coverage")
        elif exhausted_singles and (validated or not self.hypotheses):
            reason = "no_supported_explanation" if not supported else "compare_alternative_explanations"
        else:
            return
        if self.budget.spend("reframe", reason=reason):
            self.reopened = True

    def _replay_proposal(self):
        if len(self.scanned) < 2 or self.budget.spent["proposal"] >= self.limits.replay_rounds:
            return
        proposal = next(self.proposals, None)
        if proposal is None or not self.budget.spend("proposal"):
            return
        try:
            if not isinstance(proposal, dict) or set(proposal) != {"operator", "fields", "evidence"}:
                raise ValueError
            query = Query(code(proposal["operator"]), tuple(code(name) for name in proposal["fields"]))
            cited = self.ledger.entries.get(proposal["evidence"])
            if (query not in self.engine.queries or not cited or cited["kind"] != "observation"
                    or cited["independence"] != "discovery"):
                raise ValueError
        except (TypeError, ValueError):
            self.rejected.append("unauthorized_query_or_unverifiable_reference")
            return
        if query not in self.scanned:
            self.supplemental_queries.add(query)

    @staticmethod
    def _membership_signature(groups, label):
        return tuple(digest(sorted(group.get(label, ()))) for group in groups)

    def _signal_groups(self, hypotheses):
        equivalent = {}
        for item in hypotheses:
            signature = self.signal_signatures[item.hypothesis_id]
            equivalent.setdefault((item.prediction, signature), []).append(item)
        result = []
        for group in equivalent.values():
            ranked = sorted(group, key=lambda item: (len(item.query.fields), item.query,
                                                     item.hypothesis_id))
            result.append({"representative": ranked[0].hypothesis_id,
                           "hypothesis_ids": [item.hypothesis_id for item in ranked],
                           "grouping": "same_entities_in_all_four_cohorts"})
        return result

    def _result(self, stop):
        supported = [item for item in self.hypotheses if item.status == "supported"]
        pending = sum(item.status == "planned" for item in self.hypotheses)
        if self.snapshot.unavailable_fields:
            self.failures.add("scope_limited")
            self.missing.add("authorized_observations")
        if stop:
            self.failures.add("budget_limited")
        if not supported:
            self.failures.add("no_supported_association")
        unscanned = self.engine.queries - self.scanned
        remaining = len(self.after_entities - self.covered)
        status = "UNKNOWN"
        if supported:
            status = "PARTIAL" if (remaining or pending or unscanned or stop
                                  or self.alert_verification != "verified"
                                  or self.snapshot.unavailable_fields) else "INVESTIGATION_SUPPORTED"
        alert = asdict(self.snapshot.alert)
        claim = alert.pop("claim")
        return {
            "original_event": alert, "claims": [claim] if claim is not None else [], "status": status,
            "root_cause_status": "UNKNOWN", "problem_revisions": self.problem.revisions,
            "alert_verification": self.alert_verification, "alert_evidence": self.original_metric_evidence,
            "hypotheses": [asdict(item) for item in self.hypotheses],
            "signal_groups": self._signal_groups(supported),
            "evidence": self.ledger.entries, "missing_data": sorted(self.missing),
            "unexplained": {"uncovered_after_entities": remaining, "total": len(self.after_entities),
                            "interpretation": "coverage_only"},
            "coverage_limitations": {"unscanned": [asdict(query) for query in sorted(unscanned)],
                                     "unvalidated": pending, "failures": sorted(self.failures)},
            "rejected_proposals": self.rejected, "stop_reason": stop or "no_new_authorized_action",
            "trace": self.budget.trace, "usage": {**self.budget.spent, "model_tokens": 0, "cost": 0},
            "human_review_required": True, "external_write": False, "auto_punish": False,
        }
