"""Private, disposable demo of the same signed endpoint routing A → B → A."""
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch


def demo_planner(context):
    """Offline feedback simulator. It uses the same proposal protocol as the provider."""
    query = next(name for name, spec in context["snapshot_queries"].items()
                 if tuple(spec["fields"]) == ("scenario",) and spec["operator"] == "category")
    observed = [(ref, item) for ref, item in context["evidence"].items() if item["status"] == "observed"]
    scan = next(((ref, item) for ref, item in observed
                 if item["tool"] == "open_distribution" and item["arguments"].get("query") == query), None)
    frame = context["question"]
    hypotheses = context["hypotheses"]
    if not hypotheses:
        return _hypothesis_task(query, "decrease", "H1", [ref for ref, _ in observed], [])
    if frame["id"] == "P0":
        if scan is None:
            return {"actions": []}
        ref, observation = scan
        focus = sorted(observation["phenomena"])
        revision = {"action": "reframe", "question": "Explain the change in report mix per distinct reporter",
                    "metric": "unique_entity_count", "focus": focus,
                    "reason": "The declared total disagrees with recomputed data and the observed report mix shifted.",
                    "cites": [ref]}
        return {"actions": [revision, *_hypothesis_task(query, "increase", "H2", [ref], focus)["actions"]]}
    return {"actions": [{"action": "request", "need": "Independent business exposure data to distinguish causes",
                          "cites": [ref for ref, _ in observed][-1:]}]}


def _hypothesis_task(query, direction, identifier, cites, focus):
    return {"actions": [
        {"action": "hypothesis", "mechanism": f"The proportion tagged fraud may {direction}",
         "entities": ["report"], "variables": [f"{direction}_in_fraud", "mix"],
         "links": [[f"{direction}_in_fraud", "changes", "mix"]],
         "covers": focus, "cites": cites, "members": []},
        {"action": "task", "tool": "validate_distribution", "arguments": {"query": query, "label": ["fraud"]},
         "checks": [{"hypothesis": identifier, "signal": "replicated_direction", "op": "eq",
                     "expected": direction, "explains": focus}]},
    ]}


def main():
    # Override inherited deployment variables before importing the existing application.
    with tempfile.TemporaryDirectory(prefix="complaint-ab-demo-") as directory:
        os.environ.update(DATA_DIR=directory, DEMO_MODE="1", APP_ENV="development",
                          SCHEDULER_ENABLED="0", WX_APPID="", WX_SECRET="")
        from fastapi.testclient import TestClient
        from server.app import db, events_api, main as service, plan_ab, platforms

        pid = "sample-platform"
        platforms.create(pid, "Synthetic demonstration", "demo")
        Path(directory, "plan-ab.json").write_text(json.dumps({
            "enabled_platforms": [pid], "model_platforms": [pid], "aggregate_platforms": [pid],
        }))
        for day, scenario in (("01", "spam"), ("02", "fraud")):
            with db.transaction():
                for index in range(240):
                    db.x("""INSERT INTO cases(platform_id,kind,reporter,target_kind,scenario,created_at,status)
                            VALUES(?,'report',?,'content',?,?,'dismissed')""",
                         (pid, f"sample-{index}", scenario, f"2026-01-{day} 12:00:00"))
        alert = {"metric": "record_count", "baseline": 240, "current": 600,
                 "before": ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
                 "after": ["2026-01-02 00:00:00", "2026-01-03 00:00:00"]}
        inputs = [
            ("A", "content.upsert", {"id": "example-post", "author": "sample", "kind": "post",
                                     "content": "This is generated demo content."}),
            ("B", "risk.anomaly", alert),
            ("A", "user.upsert", {"id": "next-user"}),
        ]
        try:
            with patch.object(plan_ab, "_model_planner", return_value=demo_planner), TestClient(service.app) as client:
                for index, (expected, kind, payload) in enumerate(inputs):
                    raw = json.dumps({"event_id": f"demo-{index}", "type": kind, "data": payload}).encode()
                    stamp = str(int(time.time()))
                    signature = events_api.sign(platforms.secret(pid, "events"), stamp, "POST", "/v1/events", raw)
                    response = client.post("/v1/events", content=raw, headers={
                        "X-CA-Platform": pid, "X-CA-Timestamp": stamp, "X-CA-Signature": signature})
                    response.raise_for_status()
                    packet = response.json()
                    if packet["plan"] != expected:
                        raise RuntimeError(f"Unexpected route for {kind}")
                    if expected == "B":
                        client.post("/admin/api/login", json={"password": "demo-admin"}).raise_for_status()
                        result = client.get(f"/admin/api/plan-ab/reviews/{packet['risk_event_no']}",
                                            params={"platform": pid})
                        result.raise_for_status()
                        review = result.json()["evidence"]
                        history = [item["status"] for item in review["model_hypotheses"]]
                        if (packet["engine"] != "cognitive_investigation" or history != ["contradicted", "supported"]
                                or len(review["problem_revisions"]) != 2):
                            raise RuntimeError("Cognitive demo did not complete revision and handoff")
                        if "channel_reports_and_exposures" not in review["cross_source"]["missing"]:
                            raise RuntimeError("Initial investigation did not report missing exposure data")
                        supplemental = {
                            "before": {"comments": {"exposures": 10_000, "reports": 180},
                                       "private_messages": {"exposures": 4_000, "reports": 60},
                                       "other": {"exposures": 0, "reports": 0}},
                            "after": {"comments": {"exposures": 10_000, "reports": 60},
                                      "private_messages": {"exposures": 4_000, "reports": 180},
                                      "other": {"exposures": 0, "reports": 0}},
                        }
                        review_path = f"/admin/api/plan-ab/reviews/{packet['risk_event_no']}"
                        update = client.post(review_path + "/supplements", params={"platform": pid},
                                             json={"expected_revision": 0, "observations": supplemental})
                        update.raise_for_status()
                        result = client.get(review_path, params={"platform": pid})
                        result.raise_for_status()
                        followup = result.json()["evidence"]["followups"][0]
                        comparison = followup["result"]["cross_source"]
                        if (not comparison["report_totals_match"]
                                or comparison["channels"]["private_messages"]["after"]["reports_per_1000_exposures"] != 45):
                            raise RuntimeError("Supplemental investigation did not reconcile channel evidence")
                        packet.update(followup_revision=followup["revision"], cross_source=comparison,
                                      problem_revisions=[row["id"] for row in review["problem_revisions"]],
                                      hypothesis_statuses=history, planner_source="offline_feedback_simulator")
                    print(json.dumps({"type": kind, **packet}, ensure_ascii=False))
        finally:
            # Closing the test app's SQLite handle allows Windows to remove the temporary directory.
            db._db.close()


if __name__ == "__main__":
    main()
