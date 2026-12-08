"""Reference platform receiver: validate and persist advice before replying 2xx."""
import hashlib
import json
import sqlite3
from contextlib import closing

from ca_client import verify_callback


class Inbox:
    def __init__(self, database, platform_id, events_secret):
        self.database = database
        self.platform_id = platform_id
        self.events_secret = events_secret
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS receipts (
                    platform_id TEXT NOT NULL, delivery_id INTEGER NOT NULL, body_hash TEXT NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (platform_id, delivery_id)
                );
                CREATE TABLE IF NOT EXISTS case_updates (
                    platform_id TEXT NOT NULL, case_no TEXT NOT NULL, delivery_id INTEGER NOT NULL,
                    latest_update TEXT NOT NULL, PRIMARY KEY (platform_id, case_no)
                );
            """)

    def receive(self, headers, body):
        if len(body) > 65_536:
            return 413
        headers = {key.lower(): value for key, value in headers.items()}
        if headers.get("x-ca-platform") != self.platform_id or not verify_callback(self.events_secret, headers, body):
            return 401
        try:
            message = json.loads(body)
            payload = message["payload"]
            delivery = message["id"]
            kind = message["kind"]
            if (not isinstance(payload, dict) or payload.get("external_write") is not False
                    or type(delivery) is not int or not 0 < delivery < 2**63
                    or kind not in ("case.recommendation", "case.status", "user.notify")):
                return 400
            case_no = payload.get("case_no")
            if kind in ("case.recommendation", "case.status") and (
                    not isinstance(case_no, str) or not 0 < len(case_no) <= 64):
                return 400
        except (KeyError, ValueError, TypeError):
            return 400

        encoded = json.dumps(payload, ensure_ascii=False)
        digest = hashlib.sha256(body).hexdigest()
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT body_hash FROM receipts WHERE platform_id=? AND delivery_id=?",
                                    (self.platform_id, delivery)).fetchone()
            if existing:
                return 204 if existing[0] == digest else 409
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?,?)", (self.platform_id, delivery, digest, kind, encoded))
            if kind in ("case.recommendation", "case.status"):
                conn.execute("""INSERT INTO case_updates VALUES(?,?,?,?)
                    ON CONFLICT(platform_id,case_no) DO UPDATE
                    SET delivery_id=excluded.delivery_id, latest_update=excluded.latest_update
                    WHERE excluded.delivery_id > case_updates.delivery_id""",
                    (self.platform_id, case_no, delivery, encoded))
        return 204
