"""Offline acceptance for platform handoff, enterprise login, alerts and OCR."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

_DATA = tempfile.TemporaryDirectory(prefix="complaint-platform-ops-")
os.environ.update(DATA_DIR=_DATA.name, APP_ENV="test", ADMIN_TOKEN="platform-ops-test-admin",
                  STAFF_TOKENS="reviewer:reviewer:platform-ops-reviewer",
                  DEMO_MODE="0", WX_APPID="", WX_SECRET="", SCHEDULER_ENABLED="0",
                  LLM_API_KEY="", DEEPSEEK_API_KEY="",
                  NO_PROXY="127.0.0.1,localhost", STAFF_OIDC_ENABLED="0", CASE_OCR_ENABLED="0")
for _proxy_variable in tuple(os.environ):
    if _proxy_variable.lower() in ("http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(_proxy_variable)
from server.app import adapters, alert_email, alerting, db, events_api, main, opsconfig, outbox, platforms, rules, staff_sso

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples" / "generic-platform"))
from callback_inbox import Inbox


class PlatformOperations(unittest.TestCase):
    def test_http_partner_pull_retry_and_revocation_receipt(self):
        pid = "partner-loopback"
        platforms.create(pid, "Loopback partner", "test")
        secret = platforms.secret(pid, "events")
        database = Path(_DATA.name, "partner.sqlite")
        inbox = Inbox(database, pid, secret)
        callbacks = []
        content = {"event_id": "content-001", "type": "content.upsert", "data": {
            "id": "post-1", "kind": "post", "author": "writer", "content": "Synthetic promotion"}}
        report = {"event_id": "report-001", "type": "report.created", "data": {
            "reporter": "reader", "target": {"kind": "content", "id": "post-1"}, "reason": "Synthetic report"}}

        class Partner(BaseHTTPRequestHandler):
            def do_GET(self):
                if urlsplit(self.path).path != "/events" or self.headers.get("Authorization") != "Bearer local-test-only":
                    self.send_error(403)
                    return
                packet = json.dumps({"items": [content, report], "next_cursor": ""}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(packet)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                code = inbox.receive(dict(self.headers), body)
                callbacks.append((dict(self.headers), body, code))
                # Drop the first acknowledgement after persisting the receipt.
                self.send_response(503 if len(callbacks) == 1 and code == 204 else code)
                self.end_headers()

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Partner) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            platforms.update(pid, "test", adapter="http_readonly", callback_url=base + "/callback",
                             config_={"base_url": base, "token_env": "FIXTURE_READ_TOKEN"})
            original = events_api.process

            def temporary(platform, event):
                if event["type"] == "report.created":
                    raise HTTPException(503, "temporary")
                return original(platform, event)

            try:
                with patch.dict(os.environ, {"FIXTURE_READ_TOKEN": "local-test-only"}), patch.object(rules, "process_async"):
                    with patch.object(events_api, "process", side_effect=temporary):
                        first = adapters.sync(pid)
                        self.assertEqual(first["pulled"], 1)
                        self.assertEqual(first["rejected"], 0)
                        self.assertTrue(first["errors"])
                    second = adapters.sync(pid)
                    self.assertEqual((second["pulled"], second["duplicates"]), (1, 1), second)
                case = db.one("SELECT id,no FROM cases WHERE platform_id=? AND kind='report'", (pid,))
                rules.update_case(case["id"], status="pending_review")
                self.assertTrue(rules.execute(case["id"], "R-SPAM", "remove_content", "staff:admin", "fixture"))
                self.assertEqual(outbox.deliver_due()["failed"], 1, (outbox.listing(pid), callbacks))
                db.x("UPDATE platform_outbox SET next_at=? WHERE platform_id=?", (db.now(), pid))
                outbox.deliver_due()
                self.assertEqual(callbacks[0][2], 204)
                self.assertGreaterEqual(sum(body == callbacks[0][1] for _, body, _ in callbacks), 2)
                self.assertTrue(rules.revoke(case["id"], "staff:admin", "fixture correction"))
                outbox.deliver_due()
                self.assertEqual(inbox.receive(callbacks[0][0], callbacks[0][1]), 204)
                with closing(sqlite3.connect(database)) as conn:
                    packet = json.loads(conn.execute("SELECT latest_update FROM case_updates WHERE case_no=?",
                                                     (case["no"],)).fetchone()[0])
                    self.assertEqual(packet["event"], "revoked")
                    self.assertFalse(packet["external_write"])
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],
                                     len({json.loads(body)["id"] for _, body, _ in callbacks}))
                self.assertEqual(inbox.receive({**callbacks[0][0], "X-CA-Platform": "wrong"}, callbacks[0][1]), 401)
            finally:
                server.shutdown()
                thread.join(3)

    @unittest.skipUnless(importlib.util.find_spec("jwt") and importlib.util.find_spec("cryptography"), "install OIDC extras")
    def test_enterprise_login_signed_token_binding_and_replay(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        issuer = "https://idp.example.invalid"
        auth = {"STAFF_OIDC_ENABLED": "1", "STAFF_OIDC_ISSUER": issuer,
                "STAFF_OIDC_AUTHORIZATION_URL": issuer + "/authorize", "STAFF_OIDC_TOKEN_URL": issuer + "/token",
                "STAFF_OIDC_JWKS_URL": issuer + "/jwks", "STAFF_OIDC_CLIENT_ID": "fixture-client",
                "STAFF_OIDC_CLIENT_SECRET": "fixture-only", "STAFF_OIDC_REDIRECT_URI": "https://testserver/admin/sso/callback",
                "STAFF_OIDC_BINDINGS": '{"employee-1":"reviewer"}'}
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        jwk.update(kid="fixture-signing", use="sig")
        with patch.dict(os.environ, auth), TestClient(main.app, base_url="https://testserver") as client:
            init = client.get("/admin/sso/start", follow_redirects=False)
            values = {key: value[0] for key, value in parse_qs(urlsplit(init.headers["location"]).query).items()}

            def provider(request):
                if request.url.path == "/token":
                    form = parse_qs(request.content.decode())
                    import hashlib
                    challenge = base64.urlsafe_b64encode(
                        hashlib.sha256(form["code_verifier"][0].encode()).digest()).decode().rstrip("=")
                    self.assertEqual(challenge, values["code_challenge"])
                    now = int(time.time())
                    token = jwt.encode({"iss": issuer, "sub": "employee-1", "aud": "fixture-client", "iat": now,
                                        "exp": now + 90, "nonce": values["nonce"] if form["code"] == ["valid"] else "wrong"},
                                       private, algorithm="RS256", headers={"kid": "fixture-signing"})
                    return httpx.Response(200, json={"id_token": token})
                return httpx.Response(200, json={"keys": [jwk]})

            real_client = httpx.Client
            with patch.object(staff_sso.httpx, "Client", side_effect=lambda **params: real_client(
                    transport=httpx.MockTransport(provider), **params)):
                bad = client.get("/admin/sso/callback", params={"code": "valid", "state": "wrong"})
                self.assertEqual(bad.status_code, 401)
                result = client.get("/admin/sso/callback", params={"code": "valid", "state": values["state"]},
                                    follow_redirects=False)
                self.assertEqual(result.status_code, 303, result.text)
                self.assertEqual(client.get("/admin/api/me").json()["role"], "reviewer")
                self.assertEqual(client.get("/admin/sso/callback", params={"code": "valid", "state": values["state"]},
                                            headers={"Cookie": staff_sso.COOKIE + "=" + values["state"]}).status_code, 401)
                with patch.dict(os.environ, {"STAFF_OIDC_BINDINGS": '{"employee-1":"admin"}'}):
                    self.assertEqual(client.get("/admin/api/me").status_code, 401)
                init = client.get("/admin/sso/start", follow_redirects=False)
                values = {key: value[0] for key, value in parse_qs(urlsplit(init.headers["location"]).query).items()}
                self.assertEqual(client.get("/admin/sso/callback", params={"code": "invalid", "state": values["state"]}).status_code, 401)

    def test_smtp_alert_retries_and_uses_tls_with_masked_content(self):
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        smtp.send_message.side_effect = [alert_email.smtplib.SMTPException("fixture"), {},
                                         alert_email.smtplib.SMTPException("recovery fixture"), {}]
        alert = {"key": "smtp-fixture", "level": "warning", "name": "Test alert",
                 "message": "masked@example.invalid 13812345678"}
        smtp_settings = {"ALERT_SMTP_HOST": "smtp.example.invalid", "ALERT_SMTP_FROM": "from@example.invalid",
                         "ALERT_SMTP_TO": "to@example.invalid", "ALERT_SMTP_TLS": "starttls"}
        smtp_settings["ALERT_WECOM_WEBHOOK"] = "https://wecom.example.invalid/fixture"
        wecom = MagicMock(return_value=("sent", ""))
        with patch.dict(os.environ, smtp_settings), patch.object(alert_email.smtplib, "SMTP", return_value=smtp):
            opsconfig.put("alert_channels", {"email": {"enabled": True}, "wecom": {"enabled": True}}, "test")
            try:
                self.assertIn("failed", {item["status"] for item in alerting.dispatch([alert], sender=wecom)["deliveries"]})
                self.assertIn("sent", {item["status"] for item in alerting.dispatch([alert], sender=wecom)["deliveries"]})
                self.assertEqual(alerting.dispatch([alert], sender=wecom)["deliveries"], [])
                recovered = alerting.dispatch([], sender=wecom)
                self.assertEqual({d["channel"]: d["status"] for d in recovered["deliveries"]}, {"wecom": "sent", "email": "failed"})
                self.assertEqual(alerting.dispatch([], sender=wecom)["deliveries"],
                                 [{"channel": "email", "alert": alert["key"], "kind": "recovery", "status": "sent"}])
                self.assertEqual(alerting.dispatch([], sender=wecom)["deliveries"], [])
                self.assertEqual(smtp.send_message.call_count, 4)
                self.assertEqual(smtp.starttls.call_count, 4)
                self.assertEqual(wecom.call_count, 2)
                message = smtp.send_message.call_args_list[1].args[0].get_content()
                self.assertNotIn("masked@example.invalid", message)
                self.assertNotIn("13812345678", message)
                self.assertIn("已恢复", smtp.send_message.call_args.args[0].get_content())
            finally:
                opsconfig.put("alert_channels", {}, "test")

    @unittest.skipUnless(shutil.which("tesseract") and importlib.util.find_spec("PIL"), "install Tesseract and Pillow")
    def test_local_ocr_from_staff_case_and_no_persisted_text(self):
        from PIL import Image, ImageDraw, ImageFont

        bitmap = Image.new("RGB", (1000, 240), "white")
        font = ImageFont.load_default(size=60)
        ImageDraw.Draw(bitmap).text((40, 65), "Evidence 428", font=font, fill="black")
        raw = io.BytesIO()
        bitmap.save(raw, format="PNG")
        cid = db.x("INSERT INTO cases(no,kind,status,platform_id) VALUES('OCR-FIXTURE','report','pending_review','default')")
        path = f"/admin/api/cases/{cid}/ocr"
        with patch.dict(os.environ, {"CASE_OCR_ENABLED": "1", "CASE_OCR_LANGUAGES": "eng"}), TestClient(main.app) as client:
            headers = {"Content-Type": "image/png"}
            self.assertEqual(client.post(path, headers=headers, content=raw.getvalue()).status_code, 401)
            client.post("/admin/api/login", json={"password": "platform-ops-reviewer"}).raise_for_status()
            self.assertEqual(client.post(path, headers=headers, content=raw.getvalue()).status_code, 404)
            client.post("/admin/api/login", json={"password": "platform-ops-test-admin"}).raise_for_status()
            self.assertEqual(client.post(path, headers=headers, content=b"not png").status_code, 415)
            result = client.post(path, headers=headers, content=raw.getvalue())
            self.assertEqual(result.status_code, 200, result.text)
            self.assertIn("Evidence 428", result.json()["text"])
            self.assertEqual(result.json()["status"], "needs_human_review")
            self.assertNotIn("Evidence 428", str(db.q("SELECT * FROM audit WHERE case_id=?", (cid,))))


if __name__ == "__main__":
    unittest.main()
