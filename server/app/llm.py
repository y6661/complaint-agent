"""模型适配层：OpenAI 兼容接口，默认 DeepSeek。

V0.7 治理：
- 用途隔离：每次调用记在 llm_calls 表，带 purpose（chat 客服对话 / investigate 举报研判），两类成本分开统计、不混用。
- 预算：LLM_DAILY_TOKENS_CHAT / LLM_DAILY_TOKENS_INVESTIGATE（每天 token 上限，0 = 不限）。超预算直接抛 BudgetExceeded，
  上层兜底：客服转人工 / 案件转人工，不会静默降低审核标准。
- 超时与重试：LLM_TIMEOUT（秒，默认 60），LLM_RETRIES（默认 2，指数退避，只重试超时/连接/限流/5xx）。
- 降级：设置了 LLM_FALLBACK_MODEL 时，主模型重试用尽后用备用模型再试一次。
- 缓存：temperature=0 的 JSON 调用（分类、摘要）按消息哈希缓存 1 小时，命中不计 token。
- 价格：LLM_PRICE_IN / LLM_PRICE_OUT（每百万 token 的价格，用于成本估算；不填则只统计 token）。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field

from . import config, db

PURPOSE: contextvars.ContextVar = contextvars.ContextVar("llm_purpose", default=("chat", ""))
# V2 No.009：分级调度为本次调用指定的模型（只能是部署允许的模型，见 llmgov.allowed_models）
MODEL_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("llm_model_override", default="")

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, purpose TEXT, ref TEXT, model TEXT, kind TEXT,
  prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, latency_ms INTEGER DEFAULT 0,
  ok INTEGER DEFAULT 1, cached INTEGER DEFAULT 0, retries INTEGER DEFAULT 0, error TEXT DEFAULT '', created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_calls ON llm_calls(purpose, created_at);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class LLMReply:
    content: str
    tool_calls: list[dict]  # [{"id","name","arguments"(str)}]
    usage: dict = field(default_factory=dict)


def _envint(name: str, default: int) -> int:
    try:
        return int(config.env(name, str(default)) or default)
    except ValueError:
        return default


def used_today(purpose: str) -> int:
    day = db.now()[:10]
    r = db.one("SELECT COALESCE(SUM(prompt_tokens+completion_tokens),0) n FROM llm_calls WHERE purpose=? AND created_at>=?",
               (purpose, day))
    return r["n"]


def check_budget(purpose: str):
    lim = _envint("LLM_DAILY_TOKENS_" + purpose.upper(), 0)
    if lim and used_today(purpose) >= lim:
        raise BudgetExceeded(f"今日{('客服对话' if purpose == 'chat' else '举报研判')} LLM 预算已用完（{lim} tokens），转人工")


def _log(kind, model, usage, ms, ok, cached=0, retries=0, err=""):
    p, ref = PURPOSE.get()
    db.x("""INSERT INTO llm_calls(purpose,ref,model,kind,prompt_tokens,completion_tokens,latency_ms,ok,cached,retries,error,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
         (p, str(ref)[:60], model, kind, usage.get("prompt", 0), usage.get("completion", 0), ms, int(ok), cached, retries, err[:300], db.now()))


TRACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_traces (
  id INTEGER PRIMARY KEY AUTOINCREMENT, purpose TEXT, ref TEXT, kind TEXT, step INTEGER,
  input TEXT, output TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_traces ON llm_traces(ref, id);
"""


def _trace(kind: str, messages: list, output) -> None:
    """LLM_TRACE=1 时逐次记下模型的输入（最后一条消息）和完整输出，用于评测时逐步回看。默认关闭：正式环境不留原文。"""
    if config.env("LLM_TRACE", "0") != "1":
        return
    try:
        p, ref = PURPOSE.get()
        last = messages[-1] if messages else {}
        content = last.get("content") if isinstance(last, dict) else last
        with db._lock:
            db._db.executescript(TRACE_SCHEMA)
        n = db.one("SELECT COUNT(*) n FROM llm_traces WHERE ref=? AND purpose=?", (str(ref)[:60], p))["n"]
        db.x("INSERT INTO llm_traces(purpose,ref,kind,step,input,output,created_at) VALUES(?,?,?,?,?,?,?)",
             (p, str(ref)[:60], kind, n + 1,
              json.dumps({"role": last.get("role") if isinstance(last, dict) else "", "content": content,
                          "messages": len(messages)}, ensure_ascii=False, default=str)[:60_000],
              json.dumps(output, ensure_ascii=False, default=str)[:60_000], db.now()))
    except Exception:  # noqa: BLE001  记录失败不影响研判
        pass


_cache: dict = {}
_cache_lock = threading.Lock()


class LLM:
    def __init__(self):
        if not config.LLM_API_KEY:
            raise RuntimeError("还没配置 LLM_API_KEY（server/.env）")
        from openai import OpenAI
        self.client = OpenAI(api_key=config.LLM_API_KEY, base_url=config.LLM_BASE_URL, timeout=_envint("LLM_TIMEOUT", 60), max_retries=0)
        self.model = config.LLM_MODEL
        self.fallback = config.env("LLM_FALLBACK_MODEL")

    def _kwargs(self, messages, tools=None, json_mode=False, temperature=0.3, model=None):
        kw = {"model": model or self.model, "messages": messages, "temperature": temperature}
        if tools:
            kw["tools"] = tools
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        if "deepseek" in config.LLM_BASE_URL:
            kw["extra_body"] = {"thinking": {"type": config.LLM_THINKING}}
        return kw

    def _create(self, kind: str, **kw):
        """预算检查 → 调用（超时/重试/降级）→ 记账。"""
        purpose = PURPOSE.get()[0]
        check_budget(purpose)
        retries = _envint("LLM_RETRIES", 2)
        primary = MODEL_OVERRIDE.get() or self.model
        models = [primary] + ([self.fallback] if self.fallback and self.fallback != primary else [])
        last = None
        n = 0
        for model in models:
            for attempt in range(retries + 1):
                t0 = time.time()
                try:
                    resp = self.client.chat.completions.create(**self._kwargs(**kw, model=model))
                    u = resp.usage
                    usage = {"prompt": getattr(u, "prompt_tokens", 0) or 0, "completion": getattr(u, "completion_tokens", 0) or 0}
                    _log(kind, model, usage, int((time.time() - t0) * 1000), True, retries=n)
                    return resp, usage
                except Exception as e:  # noqa: BLE001
                    last = e
                    n += 1
                    transient = type(e).__name__ in ("APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError") \
                        or getattr(e, "status_code", 0) in (429, 500, 502, 503, 504)
                    _log(kind, model, {}, int((time.time() - t0) * 1000), False, retries=n, err=f"{type(e).__name__}: {e}")
                    if not transient:
                        raise
                    time.sleep(min(8, 0.5 * 2 ** attempt))
        raise last  # type: ignore[misc]

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        resp, usage = self._create("chat", messages=messages, tools=tools)
        msg = resp.choices[0].message
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments or "{}"}
                 for c in (msg.tool_calls or [])]
        _trace("chat", messages, {"content": msg.content or "", "tool_calls": calls})
        return LLMReply(content=msg.content or "", tool_calls=calls, usage=usage)

    def json(self, system: str, user: str) -> dict:
        """要求模型只返回 JSON 对象，解析失败返回空 dict。temperature=0，结果缓存 1 小时。"""
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        key = hashlib.sha1(json.dumps(msgs, ensure_ascii=False).encode()).hexdigest()
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.time():
                _log("json", self.model, {}, 0, True, cached=1)
                return dict(hit[1])
        resp, _ = self._create("json", messages=msgs, json_mode=True, temperature=0)
        text = resp.choices[0].message.content or "{}"
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            try:
                out = json.loads(m.group(0)) if m else {}
            except json.JSONDecodeError:
                out = {}
        with _cache_lock:
            if len(_cache) > 2000:
                _cache.clear()
            _cache[key] = (time.time() + 3600, out)
        return out


    def plan_b_turn(self, system: str, context: dict, *, max_bytes: int = 24_000, timeout: float = 4,
                    max_tokens: int = 768) -> dict:
        """B 调查 Agent 的一轮：JSON 模式、temperature=0、不自动重试，照常记 token 和预算。
        默认参数是聚合调查用的；案件调查上下文更大、要等更久，由调用方放宽。"""
        check_budget(PURPOSE.get()[0])
        remaining = context.get("limits", {}).get("remaining_seconds", timeout)
        if remaining <= 0:
            raise BudgetExceeded("Plan B investigation time budget exhausted")
        user = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        if len(user.encode("utf-8")) > max_bytes:
            raise ValueError("Plan B model context exceeds its byte budget")
        kw = self._kwargs([{"role": "system", "content": system}, {"role": "user", "content": user}],
                          json_mode=True, temperature=0)
        start = time.monotonic()
        try:
            response = self.client.with_options(timeout=min(timeout, remaining), max_retries=0).chat.completions.create(
                **kw, max_tokens=max_tokens)
        except Exception as exc:
            _log("plan_b", self.model, {}, int((time.monotonic() - start) * 1000), False,
                 err=type(exc).__name__)
            raise
        usage = response.usage
        _log("plan_b", self.model, {"prompt": getattr(usage, "prompt_tokens", 0) or 0,
                                    "completion": getattr(usage, "completion_tokens", 0) or 0},
             int((time.monotonic() - start) * 1000), True)
        text = response.choices[0].message.content or "{}"
        _trace("plan_b", kw["messages"], text)
        return json.loads(text)


def cost_stats(days: int = 30) -> list[dict]:
    """按用途分开统计：调用数、失败数、缓存命中、token、平均耗时、估算费用。客服与研判不混用。"""
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.q("""SELECT purpose, COUNT(*) calls, SUM(ok=0) failed, SUM(cached) cached, SUM(prompt_tokens) pin, SUM(completion_tokens) pout,
                   CAST(AVG(CASE WHEN cached=0 AND ok=1 THEN latency_ms END) AS INTEGER) avg_ms, COUNT(DISTINCT ref) refs
                   FROM llm_calls WHERE created_at>=? GROUP BY purpose""", (since,))
    pi, po = float(config.env("LLM_PRICE_IN", "0") or 0), float(config.env("LLM_PRICE_OUT", "0") or 0)
    for r in rows:
        r["est_cost"] = round(((r["pin"] or 0) * pi + (r["pout"] or 0) * po) / 1e6, 4) if (pi or po) else None
        r["per_ref_tokens"] = round(((r["pin"] or 0) + (r["pout"] or 0)) / r["refs"]) if r["refs"] else 0
        r["budget_daily"] = _envint("LLM_DAILY_TOKENS_" + r["purpose"].upper(), 0) or None
        r["used_today"] = used_today(r["purpose"])
    return rows


_llm: LLM | None = None


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        _llm = LLM()
    return _llm
