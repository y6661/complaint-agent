"""运维参数（Aris 2026-12-06 决策 4、5、7）：审核 SLA、容灾目标、定时备份、异地加密备份、外部告警通道与告警策略。

- 存在 ops_settings 表，管理员在后台调整（PUT /admin/api/ops/settings/{key}），每次修改写审计（修改前后都记）。
- 不放进 rules.json：这些参数不改变任何案件的判定和处罚，不需要走规则配置的版本流程；也就不受发布门禁约束。
- 密钥、Webhook 地址不存这里：只存「环境变量的名字」，值由部署方放在服务器环境变量里，接口和页面都不回显。
"""
from __future__ import annotations

import copy
import json
import re

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_settings (key TEXT PRIMARY KEY, value TEXT, updated_by TEXT, updated_at TEXT);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

SLA_TIERS = ("urgent_high", "high", "normal", "low", "appeal")
SLA_CN = {"urgent_high": "紧急高危", "high": "一般高危", "normal": "普通违规", "low": "低风险", "appeal": "申诉"}
LEVELS = ("info", "warning", "critical")

DEFAULTS = {
    "review_sla": {
        "urgent_high": {"response": 15, "handle": 120},
        "high": {"response": 30, "handle": 240},
        "normal": {"response": 240, "handle": 1440},
        "low": {"response": 1440, "handle": 4320},
        "appeal": {"response": 240, "handle": 2880},
        "urgent_scenarios": ["threat", "privacy"],
    },
    "dr_targets": {"rpo_hours": 1, "rto_minutes": 120},
    "dr_schedule": {"enabled": False, "interval_minutes": 30},
    "dr_offsite": {"enabled": False, "target_dir": "", "key_env": "DR_BACKUP_KEY"},
    "alert_channels": {
        "wecom": {"enabled": False, "webhook_env": "ALERT_WECOM_WEBHOOK", "min_level": "warning"},
        "sms": {"enabled": False, "reserved": True},
        "email": {"enabled": False, "min_level": "warning"},
    },
    "alert_policy": {"dedupe_minutes": 60, "max_per_hour": 20, "recovery_notice": True},
}
NAMES = {"review_sla": "审核 SLA", "dr_targets": "容灾目标（RPO / RTO）", "dr_schedule": "定时备份", "dr_offsite": "异地加密备份",
         "alert_channels": "外部告警通道", "alert_policy": "告警策略（去重 / 频率 / 恢复通知）"}
_ENV = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")


def _int(v, lo, hi, name):
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise ValueError(f"{name} 须为 {lo}–{hi} 的整数")


def _keys(v: dict, allowed, name):
    if not isinstance(v, dict):
        raise ValueError(f"{name} 须为对象")
    bad = set(v) - set(allowed)
    if bad:
        raise ValueError(f"{name} 不认识的配置项：{'、'.join(sorted(bad))}")


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def validate(key: str, v: dict):
    if key not in DEFAULTS:
        raise ValueError("可配置项：" + "、".join(DEFAULTS))
    _keys(v, DEFAULTS[key], NAMES[key])
    if key == "review_sla":
        for t in SLA_TIERS:
            if t in v:
                _keys(v[t], ("response", "handle"), f"{SLA_CN[t]}")
                full = {**DEFAULTS[key][t], **v[t]}
                _int(full["response"], 1, 43200, f"{SLA_CN[t]}响应时限（分钟）")
                _int(full["handle"], 1, 43200, f"{SLA_CN[t]}处理时限（分钟）")
                if full["response"] > full["handle"]:
                    raise ValueError(f"{SLA_CN[t]}的响应时限不能大于处理时限")
        if "urgent_scenarios" in v:
            from . import rules
            known = {r.get("scenario") for r in rules.load_cfg()["rules"].values() if r.get("scenario")}
            if not isinstance(v["urgent_scenarios"], list) or set(v["urgent_scenarios"]) - known:
                raise ValueError("urgent_scenarios 只能填已有场景：" + "、".join(sorted(known)))
    elif key == "dr_targets":
        r = v.get("rpo_hours", 1)
        if not isinstance(r, (int, float)) or isinstance(r, bool) or not 0 < r <= 168:
            raise ValueError("RPO 须为 0–168 小时")
        _int(v.get("rto_minutes", 120), 1, 10080, "RTO（分钟）")
    elif key == "dr_schedule":
        if not isinstance(v.get("enabled", False), bool):
            raise ValueError("enabled 须为布尔值")
        _int(v.get("interval_minutes", 30), 15, 1440, "备份间隔（分钟）")
    elif key == "dr_offsite":
        if not isinstance(v.get("enabled", False), bool):
            raise ValueError("enabled 须为布尔值")
        if not _ENV.match(v.get("key_env", "DR_BACKUP_KEY")):
            raise ValueError("key_env 填环境变量的名字（大写字母、数字、下划线），不要填密钥本身")
        td = v.get("target_dir", "")
        if not isinstance(td, str):
            raise ValueError("target_dir 须为字符串")
        if v.get("enabled"):
            from pathlib import Path
            from . import config
            p = Path(td)
            if not td or not p.is_absolute():
                raise ValueError("开启异地备份需要填写绝对路径（另一块盘、另一台机器的共享目录或网盘挂载目录）")
            if config.DATA_DIR.resolve() in p.resolve().parents or p.resolve() == config.DATA_DIR.resolve():
                raise ValueError("异地备份目录不能在本系统的数据目录里")
    elif key == "alert_channels":
        if "wecom" in v:
            _keys(v["wecom"], ("enabled", "webhook_env", "min_level"), "企业微信")
            w = {**DEFAULTS[key]["wecom"], **v["wecom"]}
            if not isinstance(w["enabled"], bool):
                raise ValueError("enabled 须为布尔值")
            if not _ENV.match(w["webhook_env"]):
                raise ValueError("webhook_env 填环境变量的名字，不要填 Webhook 地址本身")
            if w["min_level"] not in LEVELS:
                raise ValueError("min_level 只能是 " + "/".join(LEVELS))
        if "sms" in v:
            _keys(v["sms"], ("enabled", "reserved"), "短信")
            if v["sms"].get("enabled"):
                raise ValueError("短信未接入，请使用邮件或企业微信")
        if "email" in v:
            # Older settings include the reserved field.
            _keys(v["email"], ("enabled", "min_level", "reserved"), "邮件")
            email = {**DEFAULTS[key]["email"], **v["email"]}
            if not isinstance(email["enabled"], bool) or email["min_level"] not in LEVELS:
                raise ValueError("邮件配置需要布尔开关和有效告警级别")
    elif key == "alert_policy":
        _int(v.get("dedupe_minutes", 60), 1, 1440, "去重窗口（分钟）")
        _int(v.get("max_per_hour", 20), 1, 1000, "每小时最多发送条数")
        if not isinstance(v.get("recovery_notice", True), bool):
            raise ValueError("recovery_notice 须为布尔值")


def get(key: str) -> dict:
    r = db.one("SELECT value FROM ops_settings WHERE key=?", (key,))
    return _merge(DEFAULTS[key], json.loads(r["value"]) if r else {})


def all_settings() -> dict:
    out = {}
    for k in DEFAULTS:
        r = db.one("SELECT updated_by, updated_at FROM ops_settings WHERE key=?", (k,))
        out[k] = {"name": NAMES[k], "value": get(k), "default": DEFAULTS[k], "customized": bool(r),
                  "updated_by": r["updated_by"] if r else "", "updated_at": r["updated_at"] if r else ""}
    return out


def put(key: str, value: dict, actor: str) -> dict:
    validate(key, value)
    old = get(key)
    new = _merge(DEFAULTS[key], value)
    db.x("""INSERT INTO ops_settings(key,value,updated_by,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
         (key, json.dumps(new, ensure_ascii=False), actor, db.now()))
    from . import rules
    rules.audit(0, actor, "修改运维参数", {"key": key, "name": NAMES[key], "from": old, "to": new})
    return new
