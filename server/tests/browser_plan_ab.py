"""End-to-end reviewer browser exercise against a disposable loopback service."""
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from playwright.sync_api import expect, sync_playwright

with tempfile.TemporaryDirectory() as folder:
    os.environ.update(DATA_DIR=folder, APP_ENV="development", DEMO_MODE="0", ADMIN_TOKEN="test-browser-admin",
                      STAFF_TOKENS="scoped:reviewer:scoped-browser-reviewer",
                      LLM_API_KEY="", DEEPSEEK_API_KEY="", SCHEDULER_ENABLED="0", WX_APPID="", WX_SECRET="")
    from server.app import db, events_api, main, plan_ab, platforms, staff_access
    from server.tools.plan_ab_demo import demo_planner

    pid = "browser-test"
    Path(folder, "plan-ab.json").write_text(json.dumps({"enabled_platforms": [pid], "aggregate_platforms": [pid], "model_platforms": [pid]}))
    platforms.create(pid, "Browser Test", "browser-test")
    staff_access.set_scope("scoped", {"platforms": [pid]}, "staff:admin")
    with db.transaction():
        for day, count, distinct in ((1, 40, 40), (2, 120, 60)):
            for index in range(count):
                db.x("""INSERT INTO cases(platform_id,kind,reporter,target_kind,scenario,created_at,status)
                        VALUES(?,'report',?,'content',?,?,'dismissed')""",
                     (pid, f"synthetic-{index % distinct}", "spam" if day == 1 else "fraud", f"2026-01-0{day} 12:00:00"))

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(main.app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    simulator = patch.object(plan_ab, "_model_planner", return_value=demo_planner)
    simulator.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        payload = json.dumps({"type": "risk.anomaly", "event_id": "browser-alert", "data": {
            "metric": "record_count", "baseline": 40, "current": 120,
            "before": ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
            "after": ["2026-01-02 00:00:00", "2026-01-03 00:00:00"],
        }}).encode()
        stamp = str(int(time.time()))
        signature = events_api.sign(platforms.secret(pid, "events"), stamp, "POST", "/v1/events", payload)
        response = httpx.post(base + "/v1/events", trust_env=False, content=payload, headers={
            "X-CA-Platform": pid, "X-CA-Timestamp": stamp, "X-CA-Signature": signature})
        response.raise_for_status()
        no = response.json()["risk_event_no"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("CASE_TEST_CHROMIUM") or None,
                                                 args=["--no-proxy-server", "--single-process"])
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base + "/admin")
            page.locator("#tok").fill("test-browser-admin")
            page.locator("#login button").click()
            page.get_by_role("button", name="异常调查与补证").click()
            page.get_by_label("业务平台 ID").fill(pid)
            page.get_by_role("button", name="查询调查").click()
            page.get_by_role("button", name=no).click()
            expect(page.get_by_text("各渠道的举报量与曝光量", exact=True)).to_be_visible()
            expect(page.get_by_role("heading", name="最初怀疑什么")).to_be_visible()
            reference = page.locator("#planab-detail [data-ref]").first
            expect(reference).to_be_visible()
            reference_id = reference.get_attribute("data-ref")
            reference.click()
            expect(page.locator(f'[data-evidence="{reference_id}"]')).to_have_attribute("open", "")

            counts = {"before": ((3000, 30), (1000, 10), (0, 0)), "after": ((3000, 30), (1000, 90), (0, 0))}
            for period, rows in counts.items():
                for channel, (exposures, reports) in zip(("comments", "private_messages", "other"), rows):
                    page.locator(f'[name="{period}.{channel}.exposures"]').fill(str(exposures))
                    page.locator(f'[name="{period}.{channel}.reports"]').fill(str(reports))
            page.get_by_role("button", name="提交补证并续查").click()
            expect(page.get_by_text("补证第 1 轮")).to_be_visible()
            expect(page.get_by_role("cell", name="90.00", exact=True)).to_be_visible()
            page.get_by_text("首次调查", exact=True).click()
            expect(page.get_by_text("各渠道的举报量与曝光量", exact=True)).to_be_visible()
            page.get_by_role("button", name="风险事件中心").click()
            page.locator("#evQ").fill(no)
            page.get_by_role("button", name="筛选", exact=True).click()
            page.get_by_role("row").filter(has_text=no).get_by_role("button", name="详情").click()
            expect(page.locator("#ev-detail").get_by_role("heading", name="目前查明什么")).to_be_visible()
            assert not errors, errors
            page.context.clear_cookies()
            page.goto(base + "/admin?reviewer=fixture#dash")
            failed = []
            page.on("response", lambda response: failed.append(response.url) if response.status == 403 else None)
            page.locator("#tok").fill("scoped-browser-reviewer")
            page.locator("#login button").click()
            expect(page.get_by_text("选择左侧案件")).to_be_visible()
            expect(page.locator('nav button[data-tab="dash"]')).to_be_hidden()
            expect(page.locator('nav button[data-tab="cases"]')).to_be_visible()
            assert not failed, failed
            browser.close()
        print("Chromium passed: signed 40 → 120 report alert, first-round gap, reviewer supplement, 90.00 private-message reports per 1000 exposures")
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        db._db.close()
        simulator.stop()
