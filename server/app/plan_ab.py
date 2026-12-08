"""Combined edition. Scoped alert investigation and handoff to the risk event center."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import logging
from functools import lru_cache
from threading import BoundedSemaphore, Lock

from fastapi import HTTPException

from . import config, db, events, llm, plan_ab_observations as observations, platforms
from .investigator import SCENARIOS

EVENT_TYPE = "risk.anomaly"
REPORT_EVENT = "risk.report_review"
EVENT_TYPES = (EVENT_TYPE, REPORT_EVENT)
SOURCE = "plan_b_alert"
SOURCE_ID = "tenant-report-metadata"
FIELDS = ("scenario", "target_kind")
MAX_WINDOW_SECONDS = 31 * 86400
MAX_PERIOD_ROWS = 4000
CATEGORIES = {"scenario": set(SCENARIOS), "target_kind": {"message", "content", "user"}}
LOG = logging.getLogger(__name__)
_SLOTS = BoundedSemaphore(2)
_ENTRY_LOCKS = tuple(Lock() for _ in range(128))
MAX_FOLLOWUPS = 3


# The default edition remains operable when the research package is absent or disabled.
def _configuration():
    path = config.DATA_DIR / "plan-ab.json"
    try:
        with path.open("rb") as handle:
            raw = handle.read(32_769)
        if len(raw) > 32_768:
            raise ValueError
        document = json.loads(raw)
        if not isinstance(document, dict) or not set(document) <= {"enabled_platforms", "model_platforms", "aggregate_platforms"}:
            raise ValueError
        enabled = _platform_list(document["enabled_platforms"])
        models = _platform_list(document.get("model_platforms", []))
        aggregates = _platform_list(document.get("aggregate_platforms", []))
        if not (models | aggregates) <= enabled:
            raise ValueError
        return enabled, models, aggregates, "platform_not_enabled"
    except FileNotFoundError:
        return set(), set(), set(), "plan_b_disabled"
    except (OSError, ValueError, TypeError, KeyError):
        LOG.warning("Plan AB config invalid; alert will be routed to human review")
        return set(), set(), set(), "invalid_plan_ab_policy"


def _platform_list(values):
    if not isinstance(values, list) or any(not isinstance(item, str) or not platforms.ID_RE.fullmatch(item)
                                           or item == platforms.DEFAULT for item in values):
        raise ValueError
    return set(values)


def _policy(pid):
    enabled, _, _, reason = _configuration()
    return pid in enabled, reason


def entry_lock(pid, eid):
    return _ENTRY_LOCKS[hash((pid, eid)) % len(_ENTRY_LOCKS)]


def _model_enabled(pid):
    _, models, _, _ = _configuration()
    return pid in models


def aggregates_enabled(pid):
    _, _, aggregates, _ = _configuration()
    return observations.authorize(pid, aggregates)


def _model_planner(pid, eid):
    from research.plan_b.cognition import PROMPT

    def plan(context):
        if not _model_enabled(pid) or not config.LLM_API_KEY or llm._envint("LLM_DAILY_TOKENS_INVESTIGATE", 0) <= 0:
            raise PermissionError("Plan B model budget or authorization is missing")
        reset = llm.PURPOSE.set(("investigate", "plan-b:" + sha256(f"{pid}:{eid}".encode()).hexdigest()))
        try:
            return llm.get_llm().plan_b_turn(PROMPT, context)
        finally:
            llm.PURPOSE.reset(reset)

    return plan


def _period(value):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Each window must have a start and end")
    parsed = []
    for stamp in value:
        if not isinstance(stamp, str) or len(stamp) != 19:
            raise ValueError("Use the server time zone with YYYY-MM-DD HH:MM:SS")
        instant = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        if instant.strftime("%Y-%m-%d %H:%M:%S") != stamp or not 1970 <= instant.year <= 2100:
            raise ValueError("Invalid window date")
        parsed.append(int(instant.replace(tzinfo=timezone.utc).timestamp()))
    if not 0 < parsed[1] - parsed[0] <= MAX_WINDOW_SECONDS:
        raise ValueError("Use non-empty windows of at most 31 days")
    return tuple(parsed)


def _alert(data):
    if not isinstance(data, dict) or set(data) - {"observations"} != {"metric", "baseline", "current", "before", "after"}:
        raise ValueError("risk.anomaly requires metric, baseline, current, before and after")
    if data["metric"] not in ("record_count", "unique_entity_count"):
        raise ValueError("The built-in source supports record_count and unique_entity_count")
    for key in ("baseline", "current"):
        value = data[key]
        if value is not None and (type(value) is not int or not 0 <= value <= 10**9):
            raise ValueError("Alert values must be non-negative integer counts or null")
    before, after = _period(data["before"]), _period(data["after"])
    if before[1] > after[0] or before[1] - before[0] != after[1] - after[0]:
        raise ValueError("The two periods must be ordered, disjoint and equally long")
    if "observations" in data:
        observations.validate(data["observations"])
    return before, after


def _platform_rows(pid, data):
    return db.q(
        """SELECT id, reporter, created_at, scenario, target_kind FROM cases
           WHERE platform_id=? AND kind='report' AND created_at>=? AND created_at<?
           ORDER BY created_at, id LIMIT ?""",
        (pid, data[0], data[1], MAX_PERIOD_ROWS + 1),
    )


def _scope_snapshot(pid, eid, data, windows, groups):
    from research.plan_b.contracts import Scope

    event_id = sha256(eid.encode()).hexdigest()[:40]
    cohorts = {key: [] for key in ("before", "after", "holdout_before", "holdout_after")}
    key = platforms.secret(pid, "events").encode()

    @lru_cache(maxsize=2 * MAX_PERIOD_ROWS)
    def token(name):
        return hmac.new(key, name.encode(), sha256).hexdigest()[:40]

    for period, source_rows in zip(("before", "after"), groups):
        for row in source_rows:
            entity = token(f"reporter:{row['reporter']}" if row["reporter"] else f"record:{row['id']}")
            bucket = int(entity[:8], 16) % 2
            cohort = ("holdout_" if bucket else "") + period
            stamp = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S")
            category_values = {}
            for field in FIELDS:
                value = row[field]
                category_values[field] = value if value in CATEGORIES[field] else None
            cohorts[cohort].append({
                "record_id": token(f"row:{row['id']}"), "entity_id": entity,
                "platform_id": pid, "timestamp": int(stamp.replace(tzinfo=timezone.utc).timestamp()),
                "fields": category_values,
            })
    before, after = windows
    payload = {
        "event": {"event_id": event_id, "platform_id": pid,
                  "baseline": data["baseline"], "current": data["current"],
                  "metric": data["metric"],
                  "unit": "reports" if data["metric"] == "record_count" else "reporters",
                  "windows": dict(zip(cohorts, (before, after, before, after)))},
        "source_id": SOURCE_ID, "source_version": "v1", "partitioned_population": True,
        "catalog": [{"name": field, "kind": "category"} for field in FIELDS],
        "cohorts": cohorts,
    }
    return payload, Scope(pid, SOURCE_ID, frozenset(FIELDS), event_id)


def _manual(reason):
    return {"plan": "human", "route_reason": reason, "investigation_status": "UNKNOWN",
            "root_cause_status": "UNKNOWN", "external_write": False, "auto_punish": False,
            "human_review_required": True}


def _report_data(data):
    if (not isinstance(data, dict) or set(data) - {"case_no", "claim_summary"}
            or not isinstance(data.get("case_no"), str)
            or not platforms.SUB_RE.fullmatch(data["case_no"]) or len(data["case_no"]) > 40):
        raise ValueError("risk.report_review requires case_no and may include a de-identified claim_summary")
    claim = data.get("claim_summary")
    if claim is not None and (not isinstance(claim, str) or len(claim) > 600):
        raise ValueError("claim_summary must be de-identified text of at most 600 characters")


def _case_snapshot(pid, eid, data):
    from research.plan_b.contracts import COHORTS, Scope

    case = db.one("""SELECT target_kind,target_id,accused,scenario,created_at FROM cases
                     WHERE platform_id=? AND kind='report' AND no=?""", (pid, data["case_no"]))
    if not case:
        raise LookupError("Report case unavailable for this platform")
    kind = case["target_kind"] if case["target_kind"] in CATEGORIES["target_kind"] else None
    scenario = case["scenario"] if case["scenario"] in CATEGORIES["scenario"] else None
    facts = _report_fact_readers(pid, case, kind)
    event_id = sha256(eid.encode()).hexdigest()[:40]
    payload = {
        "event": {"event_id": event_id, "platform_id": pid, "metric": "record_count", "unit": "reports",
                  "claim": data.get("claim_summary") or (f"Reporter category hint: {scenario}" if scenario else None),
                  "windows": dict(zip(COHORTS, ((0, 1), (1, 2), (0, 1), (1, 2))))},
        "source_id": "tenant-report-case", "source_version": "v1", "catalog": [],
        "cohorts": {cohort: [] for cohort in COHORTS},
    }
    return payload, Scope(pid, "tenant-report-case", frozenset(), event_id), facts


def _report_fact_readers(pid, case, kind):
    source_sql = {
        "content": "SELECT 1 FROM c_posts WHERE platform_id=? AND id=?",
        "message": "SELECT 1 FROM c_messages WHERE platform_id=? AND id=?",
        "user": "SELECT 1 FROM c_users WHERE platform_id=? AND username=?",
    }
    target = case.get("target_id")

    def target_present():
        return bool(db.one(source_sql[kind], (pid, target))) if kind and target else None

    @lru_cache(maxsize=1)
    def report_counts():
        if not (kind and target and case["created_at"]):
            return None, None
        row = db.one(
            """SELECT COUNT(*) reports, COUNT(DISTINCT reporter) reporters FROM
               (SELECT reporter FROM cases WHERE platform_id=? AND kind='report' AND target_kind=?
                AND target_id=? AND created_at BETWEEN datetime(?, '-30 days') AND ? LIMIT ?)""",
            (pid, kind, target, case["created_at"], case["created_at"], MAX_PERIOD_ROWS + 1))
        return ((row["reports"], row["reporters"]) if row["reports"] <= MAX_PERIOD_ROWS else (None, None))

    return {"target_resolved_when_ingested": bool(case["accused"]), "target_kind": kind,
            "target_present_at_review": target_present,
            "same_target_reports_prior_30_days": lambda: report_counts()[0],
            "distinct_reporters_prior_30_days": lambda: report_counts()[1]}


def _case_tools(scope, facts):
    from research.plan_b.cognitive_tools import Tool

    def target(current_scope, _parameters):
        if current_scope != scope:
            raise PermissionError("report target outside investigation scope")
        ingested = facts["target_resolved_when_ingested"]
        present = facts["target_present_at_review"]()
        phenomena = {"target_state_changed": True} if present is not None and ingested != present else {}
        return {"signals": {"target_resolved_when_ingested": ingested, "target_present_at_review": present,
                            "target_kind": facts["target_kind"]}, "phenomena": phenomena}

    def history(current_scope, _parameters):
        if current_scope != scope:
            raise PermissionError("report history outside investigation scope")
        records = facts["same_target_reports_prior_30_days"]()
        reporters = facts["distinct_reporters_prior_30_days"]()
        phenomena = {"repeat_reporting": records - reporters} if (
            records is not None and reporters is not None and records > reporters) else {}
        return {"signals": {"same_target_reports_prior_30_days": records,
                            "distinct_reporters_prior_30_days": reporters}, "phenomena": phenomena}

    return (
        Tool("case_target", scope.source_id, "v1", "Read scoped report target metadata", (), target,
             strength=2, probe=(), family="case-record"),
        Tool("case_history", scope.source_id, "v1", "Read bounded report counts for the same scoped target", (),
             history, strength=2, cost=2, probe=(), row_cost=MAX_PERIOD_ROWS + 1, family="case-record"),
    )


def _run_model(payload, scope, planner, facts=None, *, extra_tools=()):
    from research.plan_b.adaptive import Limits
    from research.plan_b.cognition import CognitivePolicy, investigate_cognitively
    from research.plan_b.cognitive_tools import ToolGrant

    tools = _case_tools(scope, facts) if facts is not None else extra_tools
    grant = ToolGrant(scope, frozenset((tool.source, tool.name) for tool in tools))
    return investigate_cognitively(payload, grant, planner, tools=tools,
                                  limits=Limits(operations=28, seconds=24, replay_rounds=5),
                                  policy=CognitivePolicy(credits=24, open_probes=2))


def _followup_planner(planner, previous):
    history = {
        "question": previous.get("problem_revisions", [])[-1:],
        "hypotheses": [{key: row[key] for key in ("id", "mechanism", "status") if key in row}
                       for row in previous.get("model_hypotheses", [])[-8:]],
        "stop_reason": previous.get("route_reason"),
        "open_requests": previous.get("requests_for_evidence", [])[-4:],
        "instruction": ("Reassess relevant earlier hypotheses using currently authorized evidence. "
                        "Previous hypothesis and evidence IDs belong to the earlier round."),
    }

    def continue_investigation(context):
        return planner({**context, "previous_review": history})

    return continue_investigation


def prepare(pid, eid, data, typ=EVENT_TYPE, *, previous=None):
    """Compute a bounded read-only result outside the event write transaction."""
    is_report = typ == REPORT_EVENT
    if is_report:
        _report_data(data)
    else:
        windows = _alert(data)
    enabled, reason = _policy(pid)
    if not enabled:
        return _manual(reason)
    use_aggregates = not is_report and aggregates_enabled(pid)
    if "observations" in data and not use_aggregates:
        raise HTTPException(403, "平台未获授权提交跨来源聚合数据")
    use_model = _model_enabled(pid)
    if is_report and not use_model:
        return _manual("model_not_enabled")
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(503, "Investigator busy; retry the same event", headers={"Retry-After": "2"})
    comparison = None
    try:
        from research.plan_b.adaptive import Limits, investigate_event

        if is_report:
            payload, scope, facts = _case_snapshot(pid, eid, data)
            result = _run_model(payload, scope, _model_planner(pid, eid), facts)
        else:
            with db._lock:
                groups = (_platform_rows(pid, data["before"]), _platform_rows(pid, data["after"]))
            if any(len(rows) > MAX_PERIOD_ROWS for rows in groups):
                return _manual("source_window_exceeds_row_limit")
            if any(not rows for rows in groups):
                return _manual("missing_observations")
            if data["metric"] == "unique_entity_count" and any(
                    not row["reporter"] for rows in groups for row in rows):
                return _manual("missing_reporter_identifiers")
            payload, scope = _scope_snapshot(pid, eid, data, windows, groups)
            if use_aggregates:
                comparison = observations.compare(groups, data.get("observations"))
            if use_model:
                planner = _model_planner(pid, eid)
                if previous is not None:
                    planner = _followup_planner(planner, previous)
                extra = observations.tools(scope, comparison) if comparison else ()
                result = _run_model(payload, scope, planner, extra_tools=extra)
            else:
                result = investigate_event(payload, scope, limits=Limits(operations=36, seconds=2))
    except LookupError:
        raise
    except Exception:
        LOG.warning("Plan B investigation failed safely")
        return _manual("investigation_unavailable")
    finally:
        _SLOTS.release()
    summary = _manual(result["stop_reason"])
    summary.update(plan="human" if result["stop_reason"] == "planner_unavailable" else "B",
                   engine=result.get("engine", "statistical_fallback"), investigation_status=result["status"],
                   alert_verification=result.get("alert_status", result.get("alert_verification", "unverified")))
    review = summarize(result)
    if comparison is not None:
        review["cross_source"] = comparison
    return {"summary": summary, "review": review}


def summarize(report):
    if report.get("engine") == "cognitive_investigation":
        current = report["problem_revisions"][-1]["id"]
        supported = [item for item in report["hypotheses"]
                     if item["revision"] == current and item["status"] == "supported"]
        return {
            "supported_count": len(supported), "model_hypotheses": report["hypotheses"],
            "problem_revisions": report["problem_revisions"], "evidence": report["evidence"],
            "phenomena": report["phenomena"], "unexplained": report["unexplained"],
            "cognitive_failures": report["failures"], "tasks": report["tasks"], "trace": report["trace"],
            "requests_for_evidence": report["requests_for_evidence"],
            "rejected_model_actions": report["rejections"], "usage": report["usage"],
        }
    supported = [item for item in report["hypotheses"] if item["status"] == "supported"]
    # Comparable discovery/holdout subgroups can be listed once while retaining audit details.
    by_id = {item["hypothesis_id"]: item for item in supported}
    representatives = {g["representative"]: g["hypothesis_ids"] for g in report["signal_groups"]}
    selected = sorted((by_id[key] for key in representatives),
                      key=lambda h: (-abs(h["holdout_effect"]), h["hypothesis_id"]))[:10]
    evidence_refs = {report["alert_evidence"]}
    evidence_refs.update(ref for rev in report["problem_revisions"] for ref in rev["evidence"])
    signals = []
    for item in selected:
        evidence_refs.update((item["discovery_ref"], item["holdout_ref"]))
        signal = {key: item[key] for key in ("query", "label", "prediction", "holdout_effect",
                                            "discovery_ref", "holdout_ref")}
        signal["equivalent_hypotheses"] = len(representatives[item["hypothesis_id"]])
        signals.append(signal)
    return {
        "signals": signals, "supported_count": len(supported), "distinct_groups": len(representatives),
        "evidence": {ref: value for ref, value in report["evidence"].items() if ref in evidence_refs},
        "problem_revisions": report["problem_revisions"], "missing_data": report["missing_data"],
        "failure_reasons": report["coverage_limitations"]["failures"], "usage": report["usage"],
    }


def record(pid, eid, data, prepared):
    summary = prepared.get("summary", prepared)
    if summary["plan"] == "B" or summary.get("engine") == "cognitive_investigation":
        enabled, reason = _policy(pid)
        if not enabled:
            prepared = summary = _manual(reason)
        elif summary.get("engine") == "cognitive_investigation" and not _model_enabled(pid):
            prepared = summary = _manual("model_not_enabled")
    if "observations" in data and not aggregates_enabled(pid):
        raise HTTPException(403, "平台未获授权提交跨来源聚合数据")
    safe_input = {key: value for key, value in data.items() if key not in {"claim_summary", "observations"}}
    details = prepared.get("review", {})
    if "cross_source" in details and not aggregates_enabled(pid):
        raise HTTPException(403, "平台的跨来源调查权限已撤销")
    review = {**summary, "alert": safe_input, **details}
    fingerprint = "plan-ab:" + sha256(f"{pid}:{eid}".encode()).hexdigest()
    event = events.add("active", SOURCE, "other", eid, review, "system:plan-ab",
                       labels=["human_review"], fingerprint=fingerprint, platform=pid)
    if event is None:
        existing = db.one("SELECT no FROM risk_events WHERE platform_id=? AND fingerprint=?",
                          (pid, fingerprint))
        if not existing:
            raise RuntimeError("Risk handoff unavailable")
        event = existing
    return {**summary, "risk_event_no": event["no"]}


def review_row(pid, no):
    row = db.one("SELECT * FROM risk_events WHERE platform_id=? AND source=? AND no=?", (pid, SOURCE, no))
    if not row:
        raise HTTPException(404, "异常预警不存在")
    return events._row(row)


def supplement(pid, no, expected_revision, data, actor):
    observations.validate(data)
    packet_hash = sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    lock = entry_lock(pid, no)
    if not lock.acquire(blocking=False):
        raise HTTPException(503, "调查正在运行，请重试", headers={"Retry-After": "2"})
    try:
        current = review_row(pid, no)
        if not aggregates_enabled(pid):
            raise HTTPException(403, "平台未启用补证调查")
        evidence = current["evidence"]
        alert = evidence.get("alert", {})
        if "metric" not in alert:
            raise HTTPException(409, "只有异常预警支持补证续查")
        history = evidence.get("followups", [])
        if 0 <= expected_revision < len(history) and history[expected_revision]["submission_hash"] == packet_hash:
            return {"revision": expected_revision + 1, "idempotent": True}
        if (current["status"] not in ("open", "linked") or expected_revision != len(history)
                or len(history) >= MAX_FOLLOWUPS):
            raise HTTPException(409, "事件已结束、调查轮次已用完，或版本已变化")
        previous = history[-1]["result"] if history else evidence
        # Existing risk events store a shortened external event ID. Use the risk event
        # number for model accounting and scoped references in supplemental rounds.
        prepared = prepare(pid, no, {**alert, "observations": data}, previous=previous)
        result = {**prepared.get("summary", prepared), **prepared.get("review", {})}
        with db.transaction():
            latest = review_row(pid, no)
            if latest["status"] not in ("open", "linked") or latest["evidence"] != evidence:
                raise HTTPException(409, "调查版本已变化，请刷新")
            if not aggregates_enabled(pid):
                raise HTTPException(403, "平台的补证权限已撤销")
            if result.get("engine") == "cognitive_investigation" and not _model_enabled(pid):
                raise HTTPException(403, "平台的模型权限已撤销")
            revision = expected_revision + 1
            evidence["followups"] = [*history, {
                "revision": revision, "parent_revision": expected_revision,
                "submission_hash": packet_hash, "actor": actor, "created_at": db.now(),
                "observations": data, "result": result,
            }]
            db.x("UPDATE risk_events SET evidence=?,updated_at=? WHERE id=? AND platform_id=? AND source=?",
                 (json.dumps(evidence, ensure_ascii=False), db.now(), current["id"], pid, SOURCE))
            events._log(current["id"], actor, "补证续查", {"revision": revision, "parent_revision": expected_revision})
        return {"revision": revision, "idempotent": False}
    finally:
        lock.release()
