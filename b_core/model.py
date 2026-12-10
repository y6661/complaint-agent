"""模型插口的默认实现：任何 OpenAI 兼容的对话接口（默认 DeepSeek）。只用标准库，不依赖 openai 包。

和服务端（app/llm.py 的 plan_b_turn）一样：JSON 模式、temperature=0、不自动重试、每轮最多 2000 个输出 token。
密钥只从环境变量读：LLM_API_KEY（或 DEEPSEEK_API_KEY）；LLM_BASE_URL 默认 https://api.deepseek.com，LLM_MODEL 默认 deepseek-flash。
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

MAX_BYTES = 160_000


def load_env(path: str | Path) -> None:
    """读 KEY=VALUE 格式的 .env 文件到环境变量（已设置的不覆盖）。不打印任何值。"""
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class ChatPlanner:
    """planner(context) -> 一轮动作。usage 累计 token 和调用次数，方便算钱。"""

    def __init__(self, system: str, *, api_key: str | None = None, base_url: str | None = None, model: str | None = None,
                 timeout: float = 90, max_tokens: int = 2000):
        self.system = system
        self.api_key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or ""
        if not self.api_key:
            raise RuntimeError("没有模型密钥：设置环境变量 LLM_API_KEY（或用 --env 指定 .env 文件）")
        self.base_url = (base_url or os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com").rstrip("/")
        self.model = model or os.environ.get("LLM_MODEL") or "deepseek-flash"
        self.thinking = os.environ.get("LLM_THINKING", "disabled")
        self.timeout, self.max_tokens = timeout, max_tokens
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}

    def __call__(self, context: dict) -> dict:
        remaining = (context.get("limits") or {}).get("remaining_seconds", self.timeout)
        if remaining <= 0:
            raise TimeoutError("investigation time budget exhausted")
        user = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        if len(user.encode("utf-8")) > MAX_BYTES:
            raise ValueError("model context exceeds its byte budget")
        body = {"model": self.model, "temperature": 0, "max_tokens": self.max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": self.system}, {"role": "user", "content": user}]}
        if "deepseek" in self.base_url:
            body["thinking"] = {"type": self.thinking}
        req = urllib.request.Request(self.base_url + "/chat/completions", data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        start = time.monotonic()
        with urllib.request.urlopen(req, timeout=min(self.timeout, remaining)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        u = data.get("usage") or {}
        self.usage["calls"] += 1
        self.usage["prompt_tokens"] += u.get("prompt_tokens") or 0
        self.usage["completion_tokens"] += u.get("completion_tokens") or 0
        self.usage["seconds"] = round(self.usage["seconds"] + time.monotonic() - start, 2)
        return json.loads(data["choices"][0]["message"].get("content") or "{}")
