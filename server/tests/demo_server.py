"""无模型演示：用预设的研判结果跑几条举报，然后启动后台，方便截图和体验界面。

运行：.venv\\Scripts\\python -m tests.demo_server
打开 http://127.0.0.1:8791/admin ，口令 demo-admin（管理员）或 demo-reviewer（审核员）。
数据放在临时目录，不影响 data/。研判结果是写死的，不调用任何模型。
"""
import os
import tempfile

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="complaint-demo-")
os.environ["ADMIN_TOKEN"] = "demo-admin"
os.environ["STAFF_TOKENS"] = "xiaowang:reviewer:demo-reviewer"
os.environ["LLM_API_KEY"] = os.environ.get("LLM_API_KEY", "") or "none"

import uvicorn  # noqa: E402

from app import investigator, rules  # noqa: E402
from app.main import app, assign_object, Assignment  # noqa: E402

VERDICTS = {
    "C2002": {"decision": "violation", "rule_id": "R-HARASS", "confidence": 0.93, "proposed_penalty": "mute_7d",
              "summary": "对举报人进行人格侮辱，且被举报人有过同类违规",
              "reasoning": "评论直接针对举报人本人（“脑子有病吧”），与讨论内容无关；被举报人 30 天内有一次人身攻击记录，属于再犯。",
              "evidence": [{"source": "content", "id": "C2002", "quote": "脑子有病吧", "explanation": "针对个人的侮辱"}]},
    "C2005": {"decision": "no_violation", "confidence": 0.95, "summary": "属于对观点和数据的反驳，不针对个人",
              "reasoning": "评论只反驳了对方引用的数据来源，没有侮辱性词语。", "evidence": []},
    "C2004": {"decision": "uncertain", "confidence": 0.5, "summary": "语气阴阳怪气，但是否构成人身攻击需要结合社区习惯判断",
              "reasoning": "上下文里双方互相调侃过，单凭这条无法确定是攻击还是玩笑，交给人工。", "evidence": []},
}


def fake_investigate(case):
    v = dict(VERDICTS.get(case["target_id"]) or {"decision": "uncertain", "confidence": 0.3,
                                                 "summary": "演示模式没有预设这条的研判结果", "reasoning": "", "evidence": []})
    v.setdefault("scenario", investigator.guess_scenario(case))
    return v


investigator.investigate = fake_investigate
rules.process_async = lambda cid: rules.process(cid)

for reporter, target, reason in [("lu_xiaolu", "P1002", "发广告"), ("lu_xiaolu", "C2002", "骂人"),
                                 ("jubao_kuangmo", "C2005", "他人身攻击"), ("amu_yuanchuang", "C2004", "阴阳怪气")]:
    c = rules.create_case(reporter, None, target, reason, None, "")
    rules.process(c["id"])
    assign_object("case", c["id"], Assignment(name="xiaowang"), {"name": "admin"})

from fastapi.responses import HTMLResponse  # noqa: E402


@app.get("/demo-login/{who}", response_class=HTMLResponse)
def demo_login(who: str, to: str = ""):
    """仅演示用：免输口令进入后台（截图脚本也用它）。"""
    to = "".join(ch for ch in to if ch.isalnum() or ch == "/")
    tok = "demo-admin" if who == "admin" else "demo-reviewer"
    return f"<script>fetch('/admin/api/login', {{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{password:{tok!r}}})}}).then(r=>{{if(r.ok)location.replace('/admin'+({to!r}?'#'+{to!r}:''));}})</script>"


if __name__ == "__main__":
    print("演示后台：http://127.0.0.1:8791/admin   口令 demo-admin / demo-reviewer")
    uvicorn.run(app, host="127.0.0.1", port=8791)
