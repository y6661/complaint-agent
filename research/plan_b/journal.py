"""Local append-only report versions for a reviewer supplying new offline evidence."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .contracts import digest


def record_report(path, snapshot, report):
    """Store a sanitized report once per evidence/decision version. Never persist case rows or claims."""
    source = Path(path)
    alert = snapshot.alert
    serialized = dict(report)
    serialized.pop("claims", None)
    body = json.dumps(serialized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    inputs = (alert.platform_id, snapshot.source_id, alert.event_id)
    fingerprint = digest({"snapshot": snapshot.snapshot_hash, "report": serialized})
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS plan_b_attempt (
            platform_id TEXT NOT NULL, source_id TEXT NOT NULL, event_id TEXT NOT NULL,
            revision INTEGER NOT NULL, snapshot TEXT NOT NULL, fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL, report TEXT NOT NULL,
            PRIMARY KEY (platform_id, source_id, event_id, revision),
            UNIQUE (platform_id, source_id, event_id, fingerprint))""")
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """SELECT revision FROM plan_b_attempt
                   WHERE platform_id=? AND source_id=? AND event_id=? AND fingerprint=?""",
                (*inputs, fingerprint)).fetchone()
            if existing:
                return {"revision": existing[0], "snapshot": snapshot.snapshot_hash, "reused": True}
            prior = connection.execute(
                """SELECT revision, snapshot, report FROM plan_b_attempt
                   WHERE platform_id=? AND source_id=? AND event_id=? ORDER BY revision DESC LIMIT 1""",
                inputs).fetchone()
            revision = prior[0] + 1 if prior else 1
            connection.execute("INSERT INTO plan_b_attempt VALUES(?,?,?,?,?,?,?,?)",
                               (*inputs, revision, snapshot.snapshot_hash, fingerprint,
                                datetime.now(timezone.utc).isoformat(), body))
    return {"revision": revision, "previous_revision": prior[0] if prior else None,
            "previous_snapshot": prior[1] if prior else None,
            "previous_status": json.loads(prior[2])["status"] if prior else None,
            "snapshot": snapshot.snapshot_hash, "reused": False}
