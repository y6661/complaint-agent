"""Combined edition. Scoped alert investigation and handoff to the risk event center."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import logging
from functools import lru_cache
from threading import BoundedSemaphore

from fastapi import HTTPException

from . import config, db, events, platforms
from .investigator import SCENARIOS

EVENT_TYPE = "risk.anomaly"
SOURCE = "plan_b_alert"
SOURCE_ID = "tenant-report-metadata"
FIELDS = ("scenario", "target_kind")
MAX_WINDOW_SECONDS = 31 * 86400
MAX_PERIOD_ROWS = 4000
CATEGORIES = {"scenario": set(SCENARIOS), "target_kind": {"message", "content", "user"}}
LOG = logging.getLogger(__name__)
_SLOTS = BoundedSemaphore(2)


# The default edition remains operable when the research package is absent or disabled.
def _policy(pid):
    path = config.DATA_DIR / "plan-ab.json"
    try:
        with path.open("rb") as handle:
            raw = handle.read(32_769)
        if len(raw) > 32_768:
            raise ValueError
        document = json.loads(raw)
        if (set(document) != {"enabled_platforms"}
                or not isinstance(document["enabled_platforms"], list)
                or any(not isinstance(p, str) or not platforms.ID_RE.fullmatch(p)
                       or p == platforms.DEFAULT for p in document["enabled_platforms"])):
            raise ValueError
        return pid in document["enabled_platforms"], "platform_not_enabled"
    except FileNotFoundError:
        return False, "plan_b_disabled"
    except (OSError, ValueError, TypeError, KeyError):
        LOG.warning("Plan AB config invalid; alert will be routed to human review")
        return False, "invalid_plan_ab_policy"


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
    if not isinstance(data, dict) or set(data) != {"metric", "baseline", "current", "before", "after"}:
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


def prepare(pid, eid, data):
    """Compute a bounded read-only result outside the event write transaction."""
    windows = _alert(data)
    enabled, reason = _policy(pid)
    if not enabled:
        return _manual(reason)
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(503, "Investigator busy; retry the same event", headers={"Retry-After": "2"})
    try:
        from research.plan_b.adaptive import Limits, investigate_event

        # One locked read snapshot for both periods. Budget failure is referred to a reviewer.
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
        result = investigate_event(payload, scope, limits=Limits(operations=36, seconds=2))
    except Exception:
        # Log type only. Case records and exceptions may contain untrusted or sensitive values.
        LOG.warning("Plan B investigation failed safely")
        return _manual("investigation_unavailable")
    finally:
        _SLOTS.release()
    summary = _manual(result["stop_reason"])
    summary.update(plan="B", investigation_status=result["status"],
                   alert_verification=result["alert_verification"])
    return {"summary": summary, "review": summarize(result)}


def summarize(report):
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
    if summary["plan"] == "B":
        enabled, reason = _policy(pid)
        if not enabled:
            prepared = summary = _manual(reason)
    review = {**summary, "alert": data, **prepared.get("review", {})}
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
