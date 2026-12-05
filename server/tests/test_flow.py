"""不调用真实模型的流程测试：用假模型跑通 登录 → 对话 → 建工单 → 转人工 → 客服回复 → 工单更新 → 纠错。

运行：.venv\\Scripts\\python -m tests.test_flow
"""
import json
import os
import sys
import tempfile

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin"
os.environ["LLM_API_KEY"] = "fake"

from fastapi.testclient import TestClient  # noqa: E402

from app import agent, llm  # noqa: E402
from app.llm import LLMReply  # noqa: E402
from app.main import app  # noqa: E402


class FakeLLM:
    def json(self, system, user):
        last = user.rsplit("用户最新消息：", 1)[-1]
        if "交接摘要" in system:
            return {"title": "用户申诉封号", "summary": "用户 demo_user 被封号要求申诉", "facts": ["账号 demo_user"],
                    "missing": [], "suggestion": "核实处罚记录"}
        cat = "account_appeal" if "封" in last else "other"
        return {"category": cat, "emotion": "angry" if "垃圾" in last else "calm", "risk": "none",
                "wants_human": False, "feedback": "unresolved" if "没用" in last else "none"}

    def chat(self, messages, tools=None):
        last_user = [m for m in messages if m["role"] == "user"][-1]["content"]
        if messages[-1]["role"] == "tool":
            return LLMReply("根据规定，处罚 30 天内可申诉，3 个工作日内给结果。", [])
        if "账号是" in last_user:
            args = {"category": "account_appeal", "title": "账号封禁申诉", "detail": "用户认为误封",
                    "forum_account": "demo_user"}
            return LLMReply("", [{"id": "c1", "name": "create_ticket", "arguments": json.dumps(args, ensure_ascii=False)}])
        return LLMReply("", [{"id": "c0", "name": "search_knowledge", "arguments": json.dumps({"query": last_user})}])


llm._llm = FakeLLM()
c = TestClient(app)
A = {"X-Admin-Token": "test-admin"}


def check(cond, msg):
    print(("✓ " if cond else "✗ ") + msg)
    if not cond:
        sys.exit(1)


tok = c.post("/api/login", json={"device_id": "testdevice01"}).json()["token"]
H = {"Authorization": "Bearer " + tok}

r = c.post("/api/chat", json={"text": "我的号被封了怎么申诉"}, headers=H).json()
check(r["mode"] == "ai" and r["messages"][-1]["role"] == "assistant", "AI 回答规则问题")
check(r["messages"][0]["category"] == "账号处罚申诉", "意图分类正确")

r = c.post("/api/chat", json={"text": "我的账号是 demo_user，帮我申诉"}, headers=H).json()
tickets = c.get("/api/tickets", headers=H).json()
check(len(tickets) == 1 and tickets[0]["status"] == "open", "AI 调用工具建工单")
no = tickets[0]["no"]

r = c.post("/api/chat", json={"text": "没用，你们这什么垃圾客服"}, headers=H).json()
check(r["mode"] == "human", "情绪激动 + 未解决 → 转人工")
s = c.get("/admin/api/sessions?mode=human", headers=A).json()
check(len(s) == 1 and "demo_user" in s[0]["summary"], "后台看到交接摘要")
check(len(c.get("/api/tickets", headers=H).json()) == 1, "转人工沿用已有工单，不重复建")

r = c.post("/api/chat", json={"text": "在吗"}, headers=H).json()
check(r["messages"][-1]["role"] == "user", "人工模式下 AI 不再插话")

sid = s[0]["id"]
c.post(f"/admin/api/sessions/{sid}/reply", json={"text": "你好，我是客服小王，正在核实"}, headers=A)
msgs = c.get("/api/messages", headers=H).json()["messages"]
check(msgs[-1]["role"] == "staff", "用户收到人工回复")

tid = c.get("/admin/api/tickets", headers=A).json()["tickets"][0]["id"]
c.post(f"/admin/api/tickets/{tid}", json={"status": "resolved", "resolution": "核实为误封，已解封"}, headers=A)
t = c.get(f"/api/tickets/{no}", headers=H).json()
check(t["status"] == "resolved" and t["resolution"], "工单处理结果用户可见")
check(c.get("/api/messages", headers=H).json()["messages"][-1]["role"] == "system", "状态变化通知到对话")

c.post(f"/admin/api/sessions/{sid}/release", headers=A)
check(c.get("/api/messages", headers=H).json()["mode"] == "ai", "交还 AI")

c.post("/admin/api/corrections", json={"question": "被封号能找版主解封吗", "answer": "版主无权解封整站账号，需提交申诉由管理员复核"}, headers=A)
hits = c.get("/admin/api/search", params={"q": "版主能解封吗"}, headers=A).json()
check(hits[0]["source"] == "客服纠错", "纠错答案优先被检索")

# 风险关键词兜底
tok2 = c.post("/api/login", json={"device_id": "testdevice02"}).json()["token"]
r = c.post("/api/chat", json={"text": "有人在帖子里把我手机号和住址都公开了"}, headers={"Authorization": "Bearer " + tok2}).json()
check(r["mode"] == "ai", "开盒走举报流程（AI 收集信息后提交），不在对话层直接转人工")
r = c.post("/api/chat", json={"text": "有人说要上门堵我"}, headers={"Authorization": "Bearer " + tok2}).json()
check(r["mode"] == "human", "人身安全威胁 → 直接转人工")
t2 = c.get("/admin/api/tickets", headers=A).json()["tickets"]
check(any(x["priority"] == "urgent" for x in t2), "人身安全工单紧急优先级")

r = c.get("/api/messages", headers={"Authorization": "Bearer bad"})
check(r.status_code == 401, "伪造 token 被拒")
check(c.get("/admin/api/tickets").status_code == 401, "后台无口令被拒")
print("全部通过")
