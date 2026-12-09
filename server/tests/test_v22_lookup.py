"""V2.2：平台实时回查（研判时按需调用业务平台的只读接口）。

全部用合成数据和假的传输函数，不访问网络、不调用大模型（研判用脚本化的假模型按顺序调用工具）。
重点验证：配置校验、令牌不落库、只访问白名单路径、带案件号请求头、案件范围检查仍然生效、
超出范围的回查数据不留在本地、失败时退回本地数据并注明、次数上限、没配置回查的平台不发请求。
"""
import datetime as dt
import json
import os
import tempfile
import unittest
import urllib.parse

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-v22"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["SCHEDULER_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import community as cm, db, events_api, investigator, investigator_tools, lookup, main, platforms, rules  # noqa: E402
from app.llm import LLMReply  # noqa: E402

H = {"X-Admin-Token": "test-admin-v22"}
BASE = "https://lk.example.com/api"
TOKEN = "lk-lookup-token-value"


def ago(days=0, hours=0):
    return (dt.datetime.now() - dt.timedelta(days=days, hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


# 平台那边的数据（合成）
USERS = {"bad1": {"id": "bad1", "nickname": "夜行者", "joined": "2025-01-01 00:00:00", "level": 3},
         "rep1": {"id": "rep1", "nickname": "小鹿", "level": 5},
         "other": {"id": "other", "nickname": "路人"}}
CONTENTS = {
    "p1": {"id": "p1", "kind": "post", "author": "rep1", "content": "周末去爬山的照片", "created_at": ago(2)},
    "c1": {"id": "c1", "kind": "comment", "author": "bad1", "parent": "p1", "content": "我知道你住哪个小区，小心点",
           "created_at": ago(1), "edits": [{"content": "小心点", "edited_at": ago(1, 1)}]},
    "c2": {"id": "c2", "kind": "comment", "author": "other", "parent": "p1", "content": "照片好看", "created_at": ago(1)},
    "c9": {"id": "c9", "kind": "post", "author": "other", "content": "和本案无关的帖子", "created_at": ago(1)},
}
MESSAGES = [{"id": "m1", "sender": "bad1", "receiver": "rep1", "content": "别以为删了评论就没事", "created_at": ago(0, 5)}]
VIOLATIONS = {"bad1": [{"rule": "辱骂", "penalty": "禁言3天", "created_at": "2026-10-01 10:00:00"}]}


class Platform:
    """假的业务平台只读接口。"""

    def __init__(self):
        self.seen = []
        self.down = False

    def __call__(self, url, headers, timeout):
        self.seen.append((url, headers))
        if self.down:
            raise OSError("connection refused")
        assert url.startswith(BASE + "/"), url
        u = urllib.parse.urlsplit(url[len(BASE):])
        q = dict(urllib.parse.parse_qsl(u.query))
        parts = [urllib.parse.unquote(x) for x in u.path.strip("/").split("/")]
        if parts[0] == "users":
            if parts[1] not in USERS:
                return 404, None
            if len(parts) == 2:
                return 200, USERS[parts[1]]
            if parts[2] == "contents":
                return 200, {"items": [c for c in CONTENTS.values() if c["author"] == parts[1]]}
            if parts[2] == "violations":
                return 200, {"items": VIOLATIONS.get(parts[1], [])}
        if parts[0] == "contents":
            c = CONTENTS.get(parts[1])
            if not c:
                return 404, None
            if len(parts) == 2:
                return 200, c
            return 200, {"items": [x for x in CONTENTS.values() if x["id"] == parts[1] or x.get("parent") == parts[1]]}
        if parts[0] == "messages":
            if len(parts) == 2:
                m = next((x for x in MESSAGES if x["id"] == parts[1]), None)
                return (200, m) if m else (404, None)
            pair = {q.get("user_a"), q.get("user_b")}
            return 200, {"items": [m for m in MESSAGES if {m["sender"], m["receiver"]} == pair]}
        return 404, None


class ScriptedLLM:
    """按脚本依次调用工具，最后提交意见；记录每个工具返回给模型的内容。"""

    def __init__(self, calls):
        self.calls, self.i, self.results = calls, 0, []

    def chat(self, messages, tools=None):
        self.results += [m["content"] for m in messages if m.get("role") == "tool"][len(self.results):]
        if self.i < len(self.calls):
            name, args = self.calls[self.i]
            self.i += 1
            return LLMReply(content="", tool_calls=[{"id": f"t{self.i}", "name": name, "arguments": json.dumps(args)}])
        verdict = {"decision": "violation", "evidence": [{"source": "content", "id": "lk:c1", "quote": "小心点"}],
                   "summary": "威胁", "reasoning": "评论和私信构成威胁", "confidence": 0.9}
        return LLMReply(content="", tool_calls=[{"id": "done", "name": "submit_verdict", "arguments": json.dumps(verdict)}])


def setUpModule():
    rules.process_async = lambda cid: None  # 不启动后台研判线程


class Lookup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        for pid in ("lk", "nolk"):
            if not platforms.get(pid):
                cls.client.post("/admin/api/platforms", headers=H, json={"id": pid, "name": pid}).raise_for_status()
        os.environ["LK_LOOKUP_TOKEN"] = TOKEN

    def setUp(self):
        self.fake = Platform()
        events_api.LOOKUP_TRANSPORT = investigator_tools.LOOKUP_TRANSPORT = self.fake
        lookup._rate.clear()

    def tearDown(self):
        events_api.LOOKUP_TRANSPORT = investigator_tools.LOOKUP_TRANSPORT = None

    def configure(self, **kw):
        cfg = {"enabled": True, "sources": [{"name": "main", "base_url": BASE, "token_env": "LK_LOOKUP_TOKEN",
                                              "resources": ["users", "contents", "messages"]}], **kw}
        r = self.client.post("/admin/api/platforms/lk/lookup", headers=H, json={"lookup": cfg})
        self.assertEqual(r.status_code, 200, r.text)

    def report(self, pid, eid, target_id, reporter="rep1"):
        import time
        body = {"event_id": eid, "type": "report.created",
                "data": {"reporter": reporter, "target": {"kind": "content", "id": target_id}, "reason": "他威胁我"}}
        raw = json.dumps(body, ensure_ascii=False).encode()
        ts = str(int(time.time()))
        sig = events_api.sign(platforms.secret(pid, "events"), ts, "POST", "/v1/events", raw)
        r = self.client.post("/v1/events", content=raw, headers={"X-CA-Platform": pid, "X-CA-Timestamp": ts,
                                                                  "X-CA-Signature": sig, "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200, r.text)
        return rules.case_by_no(r.json()["case_no"])

    def investigate(self, case, calls):
        llm = ScriptedLLM(calls)
        orig = investigator.get_llm
        investigator.get_llm = lambda: llm
        try:
            verdict = investigator.investigate(case)
        finally:
            investigator.get_llm = orig
        return verdict, llm.results

    def test_config_validation_and_token_never_stored(self):
        bad = [{"sources": [{"name": "m", "base_url": "http://lk.example.com", "resources": ["users"]}]},
               {"sources": [{"name": "m", "base_url": BASE + "?token=x", "resources": ["users"]}]},
               {"sources": [{"name": "m", "base_url": BASE, "token_env": "lk-real-token", "resources": ["users"]}]},
               {"sources": [{"name": "a", "base_url": BASE, "resources": ["users"]},
                            {"name": "b", "base_url": BASE, "resources": ["users"]}]},
               {"sources": [{"name": "m", "base_url": BASE, "resources": ["orders"]}]},
               {"sources": [{"name": "m", "base_url": BASE, "resources": ["users"], "token": TOKEN}]},
               {"sources": [], "x": 1}, {"sources": [{"name": "m", "base_url": BASE, "resources": ["users"]}], "timeout_s": 99}]
        for cfg in bad:
            r = self.client.post("/admin/api/platforms/lk/lookup", headers=H, json={"lookup": cfg})
            self.assertEqual(r.status_code, 400, cfg)
        self.assertEqual(self.client.post("/admin/api/platforms/default/lookup", headers=H,
                                          json={"lookup": {"sources": []}}).status_code, 400)
        # 多个数据源：各管各的资源、各用各的令牌
        r = self.client.post("/admin/api/platforms/lk/lookup", headers=H, json={"lookup": {"sources": [
            {"name": "ucenter", "base_url": BASE, "token_env": "LK_UC_TOKEN", "resources": ["users"]},
            {"name": "im", "base_url": BASE, "token_env": "LK_IM_TOKEN", "resources": ["messages", "contents"]}]}})
        self.assertEqual(r.status_code, 200, r.text)
        self.configure()
        listing = self.client.get("/admin/api/platforms", headers=H).json()
        lk = next(p for p in listing["platforms"] if p["id"] == "lk")
        self.assertTrue(lk["lookup"]["enabled"])
        blob = json.dumps(db.q("SELECT * FROM platforms")) + json.dumps(db.q("SELECT detail FROM audit"))
        self.assertNotIn(TOKEN, blob, "令牌不能落库或进审计")
        self.assertIn("LK_LOOKUP_TOKEN", blob)

    def test_report_only_then_investigate_on_demand(self):
        self.configure()
        case = self.report("lk", "lk-r1", "c1")
        # 平台只推了举报：被举报评论、作者、所在帖子和举报人都是建案前实时查回来的
        self.assertEqual(case["accused"], "lk:bad1")
        self.assertEqual(cm.get_content("lk:c1")["content"], CONTENTS["c1"]["content"])
        self.assertIsNotNone(cm.get_content("lk:p1"), "上一层帖子也要查回来（范围检查和上下文用）")
        self.assertEqual(len(cm.edit_history("lk:c1")), 1)
        n_prefetch = len(self.fake.seen)
        verdict, results = self.investigate(case, [
            ("get_user_profile", {"username": "lk:bad1"}),
            ("get_thread", {}),
            ("get_interactions", {"user_a": "bad1", "user_b": "lk:rep1"}),  # 去掉前缀也能认
            ("get_violation_history", {"username": "lk:bad1"}),
            ("get_content", {"id": "lk:c9"}),  # 与本案无关的人的帖子
            ("get_user_profile", {"username": "lk:other"}),
        ])
        self.assertEqual(verdict["decision"], "violation")
        prof, thread, inter, viol, c9, other = results
        self.assertIn("夜行者", prof)
        self.assertIn("照片好看", thread)
        self.assertIn("别以为删了评论就没事", inter)
        self.assertIn("业务平台历史处罚", viol)
        self.assertIn("禁言3天", viol)
        self.assertEqual(c9, investigator_tools.DENIED)
        self.assertIsNone(cm.get_content("lk:c9"), "超出范围的回查数据不能留在本地")
        self.assertEqual(other, investigator_tools.DENIED)
        # 平台历史处罚只作参考，不写入本系统违规表
        self.assertEqual(cm.violations("lk:bad1"), [])
        calls = self.fake.seen[n_prefetch:]
        self.assertTrue(calls)
        for url, headers in self.fake.seen:
            self.assertTrue(url.startswith(BASE + "/"))
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(headers["X-CA-Purpose"], "investigate")
        self.assertTrue(all(h["X-CA-Case"] == case["no"] for _, h in calls))
        self.assertFalse(any("/users/other" in u for u, _ in self.fake.seen), "范围外的用户不应去平台查")
        log = [r for r in lookup.recent_calls("lk", 1000) if r["case_no"] == case["no"]]
        self.assertTrue(log and all(r["ok"] for r in log), log)
        self.assertNotIn(TOKEN, json.dumps(log))
        r = self.client.get("/admin/api/platforms/lookup-calls?platform=lk", headers=H)
        self.assertEqual(r.status_code, 200)

    def test_failure_falls_back_with_note_and_budget(self):
        self.configure(max_calls_per_case=2)
        case = self.report("lk", "lk-r2", "c1")
        self.fake.down = True
        _, results = self.investigate(case, [("get_message", {"id": "lk:m-unknown"})])
        self.assertTrue(results[0].startswith(investigator_tools.LOOKUP_FAILED.strip()[:10]), results[0])
        self.assertTrue(any(not r["ok"] for r in lookup.recent_calls("lk")))
        # 次数上限：超过后不再发请求，工具照样返回本地数据并注明
        self.fake.down = False
        self.fake.seen.clear()
        _, results = self.investigate(case, [("get_user_contents", {"username": "lk:bad1"}),
                                             ("get_user_contents", {"username": "lk:rep1"}),
                                             ("get_violation_history", {"username": "lk:bad1"})])
        self.assertEqual(len(self.fake.seen), 2)
        self.assertTrue(results[2].startswith(investigator_tools.LOOKUP_FAILED[:10]))

    def test_platform_without_lookup_sends_nothing(self):
        cm.upsert_content("nolk", "x1", "post", "u1", "推送过来的内容", ago(1))
        case = self.report("nolk", "nolk-r1", "x1", reporter="u2")
        self.investigate(case, [("get_user_profile", {"username": "nolk:u1"}), ("get_thread", {})])
        self.assertEqual(self.fake.seen, [])
        self.assertIsNone(lookup.session_for(case))
        # 关闭回查：填空对象
        self.configure()
        self.assertEqual(self.client.post("/admin/api/platforms/lk/lookup", headers=H, json={"lookup": {}}).status_code, 200)
        self.assertIsNone(lookup.session_for({"platform_id": "lk", "no": "x"}))

    def test_session_only_allows_whitelisted_paths(self):
        s = lookup.Session("lk", "AJ1", lookup.validate({"sources": [{"name": "m", "base_url": BASE, "resources": ["users"]}]}),
                           self.fake)
        with self.assertRaises(PermissionError):
            s.get("/admin/export", "")
        self.assertIsNone(s.get("/contents/{id}", "c1"), "没有配置 contents 资源的数据源就不查")
        s.get("/users/{id}", "../../admin")
        self.assertTrue(self.fake.seen[-1][0].startswith(BASE + "/users/..%2F..%2Fadmin"), "编号必须 URL 编码")


if __name__ == "__main__":
    unittest.main(verbosity=1)
