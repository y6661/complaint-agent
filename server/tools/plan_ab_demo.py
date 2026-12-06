"""Private, disposable demo of the same signed endpoint routing A → B → A."""
import json
import os
from pathlib import Path
import tempfile
import time


def main():
    # Override inherited deployment variables before importing the existing application.
    with tempfile.TemporaryDirectory(prefix="complaint-ab-demo-") as directory:
        os.environ.update(DATA_DIR=directory, DEMO_MODE="1", APP_ENV="development",
                          SCHEDULER_ENABLED="0", WX_APPID="", WX_SECRET="")
        from fastapi.testclient import TestClient
        from server.app import db, events_api, main as service, platforms

        pid = "sample-platform"
        platforms.create(pid, "Synthetic demonstration", "demo")
        Path(directory, "plan-ab.json").write_text(json.dumps({"enabled_platforms": [pid]}))
        for day, scenario in (("01", "spam"), ("02", "fraud")):
            with db.transaction():
                for index in range(240):
                    db.x("""INSERT INTO cases(platform_id,kind,reporter,target_kind,scenario,created_at)
                            VALUES(?,'report',?,'content',?,?)""",
                         (pid, f"sample-{index}", scenario, f"2026-01-{day} 12:00:00"))
        alert = {"metric": "record_count", "baseline": 240, "current": 240,
                 "before": ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
                 "after": ["2026-01-02 00:00:00", "2026-01-03 00:00:00"]}
        inputs = [
            ("A", "content.upsert", {"id": "example-post", "author": "sample", "kind": "post",
                                     "content": "This is generated demo content."}),
            ("B", "risk.anomaly", alert),
            ("A", "user.upsert", {"id": "next-user"}),
        ]
        try:
            with TestClient(service.app) as client:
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
                    print(json.dumps({"type": kind, **packet}, ensure_ascii=False))
        finally:
            # Closing the test app's SQLite handle allows Windows to remove the temporary directory.
            db._db.close()


if __name__ == "__main__":
    main()
