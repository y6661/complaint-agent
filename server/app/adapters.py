"""V2.1 P4：第三方业务系统适配器（占位，P4 补全）。"""
from __future__ import annotations

KINDS = ("local", "pushed", "http_readonly")


def validate_config(kind: str, cfg: dict):
    if kind not in KINDS:
        raise ValueError("适配器只能是：" + "/".join(KINDS))
    if not isinstance(cfg, dict):
        raise ValueError("适配器配置须为对象")
