"""V2.1 P6：首次启动配置向导。

什么时候出现：没有配置任何后台口令（ADMIN_TOKEN / STAFF_TOKENS 都为空，且不是演示模式）。
安全边界：
- 只接受本机访问（127.0.0.1 / ::1，且没有经过反向代理的 X-Forwarded-For / X-Real-IP 头）；
- 需要一次性配置码：启动时随机生成，只写进 DATA_DIR/setup-code.txt 和本机控制台，网页上不显示；
  连续输错 5 次作废，重新生成；
- 完成后写入 DATA_DIR/config.local.json（只补环境变量里没有的项，环境变量和 server/.env 优先），
  立即生效，向导关闭（之后访问 /setup 返回 404），配置码文件删除；
- 不提供自动处罚相关的任何开关（这些只能在后台按治理流程调整）；
- 密钥类字段（模型 Key、微信 Secret）只写入本地配置文件，不回显、不进审计。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import config

log = logging.getLogger("setup")
router = APIRouter()
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
CODE_FILE = config.DATA_DIR / "setup-code.txt"
MAX_TRIES = 5
_lock = threading.Lock()
_state = {"hash": "", "tries": 0}


def active() -> bool:
    return config.needs_setup() and not _completed()


def _completed() -> bool:
    try:
        return bool(json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8")).get("setup_completed_at"))
    except (OSError, ValueError):
        return False


def new_code() -> str:
    """生成一次性配置码，只写到本机文件和控制台。"""
    code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
    with _lock:
        _state.update(hash=hashlib.sha256(code.encode()).hexdigest(), tries=0)
    CODE_FILE.write_text(code + "\n", encoding="utf-8")
    log.warning("首次配置：请在本机浏览器打开 http://127.0.0.1:%s/setup ，配置码见 %s", config.PORT, CODE_FILE)
    return code


def _local_only(request: Request):
    if not active():
        raise HTTPException(404)
    host = request.client.host if request.client else ""
    if host not in LOCAL_HOSTS or request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        raise HTTPException(403, "首次配置只能在服务器本机的浏览器里完成")


class SetupIn(BaseModel):
    code: str
    admin_password: str
    community_name: str = ""
    service_contact: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = ""
    wx_appid: str = ""
    wx_secret: str = ""
    app_env: str = "production"


def _validate(b: SetupIn) -> dict:
    pw = b.admin_password
    if len(pw) < 16 or len(pw) > 128 or pw.strip() != pw:
        raise ValueError("管理员口令 16–128 位，首尾不能有空格")
    if len(set(pw)) < 6:
        raise ValueError("管理员口令太简单")
    if b.app_env not in ("production", "staging", "test", "development"):
        raise ValueError("运行环境只能是 production / staging / test / development")
    if bool(b.wx_appid.strip()) != bool(b.wx_secret.strip()):
        raise ValueError("微信 AppID 和 AppSecret 要么都填，要么都不填")
    if b.llm_base_url and not re.match(r"^https://[^\s?#]+$", b.llm_base_url.strip()):
        raise ValueError("模型接口地址必须是 https，且不能带查询参数")
    for name, v, n in (("社区名称", b.community_name, 40), ("客服联系方式", b.service_contact, 100), ("模型名称", b.llm_model, 60),
                       ("模型 Key", b.llm_api_key, 300), ("微信 AppID", b.wx_appid, 64), ("微信 AppSecret", b.wx_secret, 128)):
        if len(v) > n or "\n" in v or "\r" in v:
            raise ValueError(f"{name} 过长或包含换行")
    env = {"APP_ENV": b.app_env, "ADMIN_TOKEN": pw, "COMMUNITY_NAME": b.community_name.strip(),
           "SERVICE_CONTACT": b.service_contact.strip(), "LLM_API_KEY": b.llm_api_key.strip(), "LLM_BASE_URL": b.llm_base_url.strip(),
           "LLM_MODEL": b.llm_model.strip(), "WX_APPID": b.wx_appid.strip(), "WX_SECRET": b.wx_secret.strip()}
    return {k: v for k, v in env.items() if v}


def _write_local(env: dict):
    import datetime as dt
    body = {"setup_completed_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "env": env,
            "note": "由首次配置向导生成。含管理员口令和密钥，请勿提交到代码仓库或发给他人；环境变量 / server/.env 中的同名项优先。"}
    tmp = config.LOCAL_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, config.LOCAL_CONFIG)


def _apply_live(env: dict):
    """不用重启：把新配置写进当前进程（环境变量里已有的同名项不覆盖）。"""
    for k, v in env.items():
        if os.environ.get(k):
            continue
        os.environ[k] = v
        if k == "APP_ENV":
            continue  # 运行环境影响启动期的安全校验，重启后生效
        setattr(config, k, v)
    config.DEV_LOGIN = config.APP_ENV == "development" and not (config.WX_APPID or config.WX_SECRET)
    from . import llm
    llm._llm = None


@router.get("/setup", response_class=HTMLResponse, include_in_schema=False)
def setup_page(request: Request):
    _local_only(request)
    return HTMLResponse(PAGE)


@router.get("/setup/api/status", include_in_schema=False)
def setup_status(request: Request):
    _local_only(request)
    return {"needed": True, "code_file": str(CODE_FILE), "data_dir": str(config.DATA_DIR)}


@router.post("/setup/api/complete", include_in_schema=False)
def setup_complete(body: SetupIn, request: Request):
    _local_only(request)
    with _lock:
        if not _state["hash"]:
            raise HTTPException(409, "配置码还没生成，请重启服务")
        ok = hmac.compare_digest(hashlib.sha256(body.code.strip().upper().encode()).hexdigest(), _state["hash"])
        if not ok:
            _state["tries"] += 1
            if _state["tries"] >= MAX_TRIES:
                _state["hash"] = ""
        tries = _state["tries"]
    if not ok:
        if tries >= MAX_TRIES:
            new_code()
            raise HTTPException(403, "配置码错误次数太多，已作废并重新生成，请查看服务器上的配置码文件")
        raise HTTPException(403, f"配置码不对（还可以再试 {MAX_TRIES - tries} 次）")
    try:
        env = _validate(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _write_local(env)
    _apply_live(env)
    try:
        CODE_FILE.unlink()
    except OSError:
        pass
    from . import rules
    rules.audit(0, "setup", "首次配置完成", {"set": sorted(k for k in env if k not in ("ADMIN_TOKEN", "LLM_API_KEY", "WX_SECRET")),
                                          "secrets_set": sorted(k for k in env if k in ("LLM_API_KEY", "WX_SECRET"))})
    restart = env.get("APP_ENV", "production") != config.APP_ENV
    return {"ok": True, "admin": "/admin", "next": "/admin#onboarding", "restart_required": restart,
            "note": "配置已保存到本机的 config.local.json。" + ("运行环境变更需要重启服务后生效。" if restart else "")}


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>首次配置 · Complaint Agent</title>
<style>body{font:15px/1.6 system-ui,-apple-system,"Microsoft YaHei",sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#1f2328}
h1{font-size:22px}fieldset{border:1px solid #d0d7de;border-radius:8px;margin:16px 0;padding:12px 16px}legend{font-weight:600}
label{display:block;margin:8px 0 2px}input,select{width:100%;box-sizing:border-box;padding:8px;border:1px solid #d0d7de;border-radius:6px;font:inherit}
.hint{color:#59636e;font-size:13px}button{margin-top:16px;padding:10px 20px;border:0;border-radius:6px;background:#1f6feb;color:#fff;font:inherit;cursor:pointer}
#msg{margin-top:12px;white-space:pre-wrap}.err{color:#cf222e}.ok{color:#1a7f37}</style></head><body>
<h1>Complaint Agent 首次配置</h1>
<p class="hint">这个页面只能在服务器本机打开。配置码在服务器的 <code id="cf">setup-code.txt</code> 里（启动日志里也有路径），网页上不会显示。
自动处罚默认关闭，所有处罚都需要人工确认，这里不能修改。</p>
<form id="f">
<fieldset><legend>必填</legend>
<label>一次性配置码</label><input name="code" required autocomplete="off" placeholder="XXXX-XXXX-XXXX">
<label>管理员口令（至少 16 位）</label><input name="admin_password" type="password" required minlength="16" autocomplete="new-password">
<label>再输一次</label><input name="admin_password2" type="password" required minlength="16" autocomplete="new-password">
<label>运行环境</label><select name="app_env"><option value="production">正式（production）</option><option value="staging">预发布（staging）</option>
<option value="test">测试（test）</option><option value="development">开发（development，允许设备登录）</option></select></fieldset>
<fieldset><legend>社区信息（可选）</legend>
<label>名称</label><input name="community_name" maxlength="40"><label>客服联系方式</label><input name="service_contact" maxlength="100"></fieldset>
<fieldset><legend>AI 模型（可选，不填则不调用任何模型、不产生费用）</legend>
<label>API Key</label><input name="llm_api_key" type="password" autocomplete="off">
<label>接口地址（https，留空用默认）</label><input name="llm_base_url" placeholder="https://api.deepseek.com">
<label>模型名称（留空用默认）</label><input name="llm_model"></fieldset>
<fieldset><legend>微信小程序登录（可选，两项要么都填要么都不填）</legend>
<label>AppID</label><input name="wx_appid"><label>AppSecret</label><input name="wx_secret" type="password" autocomplete="off">
<p class="hint">不填也能用：其他业务系统的用户用平台令牌登录（后台「业务平台」里创建）。</p></fieldset>
<button>保存配置</button><div id="msg"></div></form>
<script>
fetch('/setup/api/status').then(r=>r.json()).then(d=>{document.getElementById('cf').textContent=d.code_file});
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const m=document.getElementById('msg');
const d=Object.fromEntries(new FormData(e.target));if(d.admin_password!==d.admin_password2){m.className='err';m.textContent='两次输入的口令不一致';return}
delete d.admin_password2;const r=await fetch('/setup/api/complete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});
const j=await r.json();if(r.ok){m.className='ok';m.textContent='已保存。'+j.note+'\\n下一步：登录后台，在「接入引导」里接入规则库、判例库和你们平台的规则引擎、向量库：';const a=document.createElement('a');a.href=j.next||j.admin;a.textContent='进入接入引导';m.appendChild(a);e.target.querySelector('button').disabled=true}
else{m.className='err';m.textContent=j.detail||'保存失败'}};
</script></body></html>"""
