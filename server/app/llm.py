"""模型适配层：OpenAI 兼容接口，默认 DeepSeek。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from openai import OpenAI

from . import config


@dataclass
class LLMReply:
    content: str
    tool_calls: list[dict]  # [{"id","name","arguments"(str)}]
    usage: dict = field(default_factory=dict)


class LLM:
    def __init__(self):
        if not config.LLM_API_KEY:
            raise RuntimeError("还没配置 LLM_API_KEY（server/.env）")
        self.client = OpenAI(api_key=config.LLM_API_KEY, base_url=config.LLM_BASE_URL, timeout=120)
        self.model = config.LLM_MODEL

    def _kwargs(self, messages, tools=None, json_mode=False, temperature=0.3):
        kw = {"model": self.model, "messages": messages, "temperature": temperature}
        if tools:
            kw["tools"] = tools
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        if "deepseek" in config.LLM_BASE_URL:
            kw["extra_body"] = {"thinking": {"type": config.LLM_THINKING}}
        return kw

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        resp = self.client.chat.completions.create(**self._kwargs(messages, tools))
        msg = resp.choices[0].message
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments or "{}"}
                 for c in (msg.tool_calls or [])]
        u = resp.usage
        usage = {"prompt": getattr(u, "prompt_tokens", 0) or 0,
                 "completion": getattr(u, "completion_tokens", 0) or 0}
        return LLMReply(content=msg.content or "", tool_calls=calls, usage=usage)

    def json(self, system: str, user: str) -> dict:
        """要求模型只返回 JSON 对象，解析失败返回空 dict。"""
        resp = self.client.chat.completions.create(**self._kwargs(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True, temperature=0))
        text = resp.choices[0].message.content or "{}"
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            try:
                return json.loads(m.group(0)) if m else {}
            except json.JSONDecodeError:
                return {}


_llm: LLM | None = None


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        _llm = LLM()
    return _llm
